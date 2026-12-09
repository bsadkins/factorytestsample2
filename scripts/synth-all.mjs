#!/usr/bin/env node
// Synthesises every committed environment config and fails on any cdk-nag or CDK error annotation.
import { spawnSync } from 'node:child_process';
import { readdirSync } from 'node:fs';

const environments = process.argv.slice(2).length
  ? process.argv.slice(2)
  : readdirSync('config')
      .filter((f) => f.endsWith('.json') && !['schema.json', 'example.json'].includes(f))
      .map((f) => f.replace(/\.json$/, ''));

let failed = false;
for (const env of environments) {
  console.log(`\n=== cdk synth (env=${env}) ===`);
  const result = spawnSync(
    'npx',
    ['cdk', 'synth', '--quiet', '--context', `env=${env}`, '--output', `cdk.out/${env}`],
    { encoding: 'utf8', env: { ...process.env, CDK_DISABLE_VERSION_CHECK: '1' } },
  );
  const output = `${result.stdout ?? ''}${result.stderr ?? ''}`;
  process.stdout.write(output);
  const nagErrors = output.split('\n').filter((line) => /^(ERROR AwsSolutions-|\[Error at .*\] AwsSolutions-)/.test(line));
  if (result.status !== 0 || nagErrors.length > 0) {
    failed = true;
    console.error(`synth failed for env=${env} (exit ${result.status}, ${nagErrors.length} cdk-nag errors)`);
  }
}
process.exit(failed ? 1 : 0);
