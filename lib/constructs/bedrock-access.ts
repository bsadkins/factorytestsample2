import { Aws } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import { NagSuppressions } from 'cdk-nag';
import { APPROVED_MODELS, ApprovedModelId, CaseInsightsConfig } from '../config';

/** ARN of the global cross-Region inference profile in the deployment Region. */
export function inferenceProfileArn(modelId: string): string {
  return `arn:${Aws.PARTITION}:bedrock:${Aws.REGION}:${Aws.ACCOUNT_ID}:inference-profile/${modelId}`;
}

/**
 * Grant a role permission to invoke the configured model through its global inference profile,
 * following the three-statement pattern AWS documents for global cross-Region inference. Also:
 * - allow the automatic Marketplace subscription for approved models only, so nobody has to enable
 *   model access by hand; and
 * - explicitly deny invoking any model that is not approved.
 */
export function grantBedrockInvoke(role: iam.Role, config: CaseInsightsConfig): void {
  const model = APPROVED_MODELS[config.bedrockModelId];
  const profileArn = inferenceProfileArn(config.bedrockModelId);
  const approvedIds = Object.keys(APPROVED_MODELS) as ApprovedModelId[];

  role.addToPolicy(
    new iam.PolicyStatement({
      sid: 'InvokeInferenceProfile',
      actions: ['bedrock:InvokeModel'],
      resources: [profileArn],
      conditions: { StringEquals: { 'aws:RequestedRegion': Aws.REGION } },
    }),
  );
  role.addToPolicy(
    new iam.PolicyStatement({
      sid: 'InvokeRegionalFoundationModelViaProfile',
      actions: ['bedrock:InvokeModel'],
      resources: [`arn:${Aws.PARTITION}:bedrock:${Aws.REGION}::foundation-model/${model.foundationModelId}`],
      conditions: { StringEquals: { 'aws:RequestedRegion': Aws.REGION, 'bedrock:InferenceProfileArn': profileArn } },
    }),
  );
  role.addToPolicy(
    new iam.PolicyStatement({
      sid: 'InvokeGlobalFoundationModelViaProfile',
      actions: ['bedrock:InvokeModel'],
      resources: [`arn:${Aws.PARTITION}:bedrock:::foundation-model/${model.foundationModelId}`],
      conditions: { StringEquals: { 'aws:RequestedRegion': 'unspecified', 'bedrock:InferenceProfileArn': profileArn } },
    }),
  );
  role.addToPolicy(
    new iam.PolicyStatement({
      sid: 'SubscribeApprovedModelsOnly',
      actions: ['aws-marketplace:Subscribe', 'aws-marketplace:ViewSubscriptions'],
      resources: ['*'],
      conditions: {
        'ForAllValues:StringEquals': { 'aws-marketplace:ProductId': approvedIds.map((id) => APPROVED_MODELS[id].marketplaceProductId) },
        StringEquals: { 'aws:CalledViaLast': 'bedrock.amazonaws.com' },
      },
    }),
  );
  role.addToPolicy(
    new iam.PolicyStatement({
      sid: 'DenyUnapprovedMarketplaceSubscriptions',
      effect: iam.Effect.DENY,
      actions: ['aws-marketplace:Subscribe'],
      resources: ['*'],
      conditions: {
        'ForAnyValue:StringNotEquals': {
          'aws-marketplace:ProductId': approvedIds.map((id) => APPROVED_MODELS[id].marketplaceProductId),
        },
      },
    }),
  );
  role.addToPolicy(
    new iam.PolicyStatement({
      sid: 'DenyUnapprovedModels',
      effect: iam.Effect.DENY,
      actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream', 'bedrock:Converse', 'bedrock:ConverseStream'],
      notResources: approvedIds.flatMap((id) => [
        inferenceProfileArn(id),
        `arn:${Aws.PARTITION}:bedrock:*::foundation-model/${APPROVED_MODELS[id].foundationModelId}`,
        `arn:${Aws.PARTITION}:bedrock:::foundation-model/${APPROVED_MODELS[id].foundationModelId}`,
      ]),
    }),
  );
  NagSuppressions.addResourceSuppressions(
    role,
    [
      {
        id: 'AwsSolutions-IAM5',
        reason:
          'aws-marketplace:Subscribe and ViewSubscriptions do not support resource-level permissions; the Allow is limited to the approved model product IDs and to calls made by Bedrock.',
        appliesTo: ['Resource::*'],
      },
    ],
    true,
  );
}
