import { IConstruct } from 'constructs';
import { NagPackSuppression, NagSuppressions } from 'cdk-nag';

/** Python 3.12 is mandated by the solution requirements, so the "latest runtime" rule is suppressed. */
export const RUNTIME_SUPPRESSION: NagPackSuppression = {
  id: 'AwsSolutions-L1',
  reason: 'Python 3.12 is the runtime mandated by the solution requirements; it is a supported Lambda runtime.',
};

/** Wildcards that IAM needs for log streams, KMS data keys, S3 objects and X-Ray. */
export const STANDARD_IAM5_SUPPRESSION: NagPackSuppression = {
  id: 'AwsSolutions-IAM5',
  reason:
    'Wildcards are limited to: log streams inside the function\'s own log group; kms:GenerateDataKey*/ReEncrypt* on the solution key; ' +
    'object keys inside the solution\'s own buckets; and X-Ray PutTraceSegments/PutTelemetryRecords, which only accept Resource "*".',
  appliesTo: [
    { regex: '/^Resource::<.*LogGroup.*\\.Arn>(:\\*)?$/g' },
    { regex: '/^Resource::arn:<AWS::Partition>:logs:.*:\\*$/g' },
    'Action::kms:GenerateDataKey*',
    'Action::kms:ReEncrypt*',
    { regex: '/^Resource::arn:<AWS::Partition>:s3:::ci-[a-z0-9]+-[a-z]+-\\d{12}-[a-z0-9-]+\\/.*$/g' },
    { regex: '/^Resource::<.*Bucket.*\\.Arn>\\/\\*$/g' },
    { regex: '/^Resource::arn:<AWS::Partition>:s3:::<[A-Za-z0-9]*Bucket[A-Za-z0-9]*>\\/.*$/g' },
    'Resource::*',
  ],
};

export function suppress(construct: IConstruct, suppressions: NagPackSuppression[]): void {
  NagSuppressions.addResourceSuppressions(construct, suppressions, true);
}
