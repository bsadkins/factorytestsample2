import { Aws, Duration, TimeZone } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import * as schedulerTargets from 'aws-cdk-lib/aws-scheduler-targets';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import { suppress } from '../nag';

export interface LambdaScheduleProps {
  readonly scheduleName: string;
  readonly description: string;
  /** cron(...) or rate(...) expression, evaluated in UTC. */
  readonly expression: string;
  readonly key: kms.IKey;
  readonly target: lambda.IFunction;
  readonly deadLetterQueue: sqs.IQueue;
}

/** An EventBridge Scheduler schedule that invokes a Lambda function, with its own execution role. */
export class LambdaSchedule extends Construct {
  readonly schedule: scheduler.Schedule;
  readonly role: iam.Role;

  constructor(scope: Construct, id: string, props: LambdaScheduleProps) {
    super(scope, id);
    this.role = new iam.Role(this, 'Role', {
      assumedBy: new iam.ServicePrincipal('scheduler.amazonaws.com', {
        conditions: { StringEquals: { 'aws:SourceAccount': Aws.ACCOUNT_ID } },
      }),
      description: `EventBridge Scheduler execution role for ${props.scheduleName}`,
    });
    this.schedule = new scheduler.Schedule(this, 'Schedule', {
      scheduleName: props.scheduleName,
      description: props.description,
      schedule: scheduler.ScheduleExpression.expression(props.expression, TimeZone.ETC_UTC),
      key: props.key,
      target: new schedulerTargets.LambdaInvoke(props.target, {
        role: this.role,
        input: scheduler.ScheduleTargetInput.fromObject({ source: 'case-insights.schedule' }),
        deadLetterQueue: props.deadLetterQueue,
        retryAttempts: 2,
        maxEventAge: Duration.hours(1),
      }),
    });
    // Applied after the target has added its grants, so the role's DefaultPolicy exists.
    suppress(this.role, [
      {
        id: 'AwsSolutions-IAM5',
        reason: 'The LambdaInvoke target grants lambda:InvokeFunction on the target function and its versions (<arn>:*).',
        appliesTo: [{ regex: '/^Resource::<.*Function.*\\.Arn>:\\*$/g' }],
      },
    ]);
  }
}
