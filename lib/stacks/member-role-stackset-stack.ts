import { CfnOutput, Stack, StackProps } from 'aws-cdk-lib';
import * as cloudformation from 'aws-cdk-lib/aws-cloudformation';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { buildMemberRoleTemplate } from '../constructs/member-role-template';
import { Names } from '../naming';

export interface CaseInsightsMemberRoleStackSetProps extends StackProps {
  readonly config: CaseInsightsConfig;
  /** Management-account Lambda roles that may assume the member role. */
  readonly trustedRoleArns: string[];
}

/**
 * Service-managed StackSet that deploys the member-account role to the targeted OUs, with automatic
 * deployment so accounts that join those OUs later receive it too. Service-managed StackSets never
 * deploy to the management account, which matches the pipeline excluding it.
 */
export class CaseInsightsMemberRoleStackSet extends Stack {
  constructor(scope: Construct, id: string, props: CaseInsightsMemberRoleStackSetProps) {
    super(scope, id, props);
    const { config } = props;
    const names = new Names(config);

    new cloudformation.CfnStackSet(this, 'MemberRoleStackSet', {
      stackSetName: names.stackSet,
      description: `Case Insights (${config.uniqueId}) member-account role ${config.memberRoleName}`,
      permissionModel: 'SERVICE_MANAGED',
      callAs: 'SELF',
      autoDeployment: { enabled: true, retainStacksOnAccountRemoval: false },
      capabilities: ['CAPABILITY_NAMED_IAM'],
      managedExecution: { Active: true },
      operationPreferences: {
        failureTolerancePercentage: 10,
        maxConcurrentPercentage: 25,
        regionConcurrencyType: 'PARALLEL',
      },
      stackInstancesGroup: [
        {
          deploymentTargets: { organizationalUnitIds: config.memberRoleTargets },
          // IAM is global, so one Region per account is enough.
          regions: [config.region],
        },
      ],
      templateBody: this.toJsonString(buildMemberRoleTemplate(config, props.trustedRoleArns)),
    });

    new CfnOutput(this, 'StackSetName', { value: names.stackSet });
    new CfnOutput(this, 'MemberRoleName', { value: config.memberRoleName });
  }
}
