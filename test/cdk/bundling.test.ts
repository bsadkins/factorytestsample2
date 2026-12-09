import { App, Stack } from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as path from 'path';
import { LAMBDA_RUNTIME, pipLayerCode, REPO_ROOT } from '../../lib/bundling';

describe('local-only bundling', () => {
  const original = process.env.CASE_INSIGHTS_PYTHON;
  afterEach(() => {
    if (original === undefined) delete process.env.CASE_INSIGHTS_PYTHON;
    else process.env.CASE_INSIGHTS_PYTHON = original;
  });

  test('a failed local pip install fails synth instead of falling back to Docker', () => {
    process.env.CASE_INSIGHTS_PYTHON = path.join(REPO_ROOT, 'no-such-python');
    const stack = new Stack(new App(), 'BundlingFailure');
    expect(
      () =>
        new lambda.LayerVersion(stack, 'Layer', {
          code: pipLayerCode(path.join(REPO_ROOT, 'src', 'layers', 'dependencies')),
          compatibleRuntimes: [LAMBDA_RUNTIME],
        }),
    ).toThrow(/Local bundling of src\/layers\/dependencies failed \(Docker is not used\)/);
  });
});
