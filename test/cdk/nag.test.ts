import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Stack } from 'aws-cdk-lib';
import { build, BuiltApp, buildDev, buildProd, DEV_FIXTURE, Json, nagErrors, templateOf } from './helpers';

const CONFIGS: Array<[string, () => BuiltApp]> = [
  ['dev', () => buildDev()],
  ['prod', () => buildProd()],
  ['dev without MCP', () => buildDev({ enableMcp: false })],
  ['dev without analytics', () => buildDev({ enableAnalytics: false, enableMcp: false })],
];

describe.each(CONFIGS)('cdk-nag AwsSolutions (%s)', (_label, make) => {
  const built = make();

  test.each(built.all.map((stack) => [stack.stackName, stack] as const))('%s has no unsuppressed errors', (_name, stack) => {
    expect(nagErrors(built, stack)).toEqual([]);
  });

  test('every suppression has a written reason', () => {
    for (const stack of built.all) {
      for (const [id, resource] of Object.entries(templateOf(stack).toJSON().Resources as Record<string, Json>)) {
        for (const rule of resource.Metadata?.cdk_nag?.rules_to_suppress ?? []) {
          expect([id, rule.id, typeof rule.reason === 'string' && rule.reason.trim().length >= 30]).toEqual([id, rule.id, true]);
        }
      }
    }
  });
});

describe('the cdk-nag gate', () => {
  test('reports unsuppressed findings on any Case Insights stack', () => {
    const built = build({ ...DEV_FIXTURE, uniqueId: 'naggate' }, (stacks) => {
      new sqs.Queue(stacks.memberRole as Stack, 'UnprotectedQueue');
    });
    const errors = nagErrors(built, built.stacks.memberRole);
    expect(errors).toEqual(
      expect.arrayContaining([expect.stringContaining('AwsSolutions-SQS3'), expect.stringContaining('AwsSolutions-SQS4')]),
    );
    expect(nagErrors(built, built.stacks.core)).toEqual([]);
  });
});
