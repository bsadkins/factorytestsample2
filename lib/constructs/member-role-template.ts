import { CaseInsightsConfig } from '../config';

/** Actions granted to the member-account role. Nothing else is allowed. */
export const MEMBER_ROLE_ACTIONS = ['support:DescribeCases', 'support:DescribeCommunications'];

/**
 * CloudFormation template deployed to every member account by the service-managed StackSet. The
 * role trusts only the given management-account Lambda roles, and only from inside the Organization.
 * `support:Describe*` actions do not support resource-level permissions, so `Resource` is `*`.
 */
export function buildMemberRoleTemplate(config: CaseInsightsConfig, trustedRoleArns: string[]): Record<string, unknown> {
  return {
    AWSTemplateFormatVersion: '2010-09-09',
    Description: `Case Insights (${config.uniqueId}) read-only AWS Support access for the management account pipeline`,
    Resources: {
      SupportCaseAnalysisRole: {
        Type: 'AWS::IAM::Role',
        Properties: {
          RoleName: config.memberRoleName,
          Description: 'Lets the Case Insights pipeline in the management account read resolved support cases',
          MaxSessionDuration: 3600,
          AssumeRolePolicyDocument: {
            Version: '2012-10-17',
            Statement: [
              {
                Sid: 'TrustCaseInsightsPipeline',
                Effect: 'Allow',
                Principal: { AWS: trustedRoleArns },
                Action: 'sts:AssumeRole',
                Condition: { StringEquals: { 'aws:PrincipalOrgID': config.orgId } },
              },
            ],
          },
          Policies: [
            {
              PolicyName: 'ReadSupportCases',
              PolicyDocument: {
                Version: '2012-10-17',
                Statement: [{ Sid: 'ReadSupportCases', Effect: 'Allow', Action: MEMBER_ROLE_ACTIONS, Resource: '*' }],
              },
            },
          ],
          Tags: [
            { Key: 'Application', Value: 'CaseInsights' },
            { Key: 'UniqueId', Value: config.uniqueId },
          ],
        },
      },
    },
    Outputs: {
      RoleArn: { Value: { 'Fn::GetAtt': ['SupportCaseAnalysisRole', 'Arn'] } },
    },
  };
}
