import { buildDev, normaliseForSnapshot, templateOf } from './helpers';

/**
 * One snapshot per stack for the dev fixture. Asset hashes are normalised (see
 * `normaliseForSnapshot`), so Lambda, layer and template edits do not churn these snapshots;
 * only infrastructure changes do. Review a snapshot diff like any other change, then run
 * `npx jest -u` to accept it.
 */
describe('dev stack snapshots', () => {
  const built = buildDev();

  test.each(built.all.map((stack) => [stack.stackName, stack] as const))('%s', (_name, stack) => {
    const template = normaliseForSnapshot(templateOf(stack).toJSON());
    expect(JSON.stringify(template)).not.toMatch(/[0-9a-f]{64}/);
    expect(template).toMatchSnapshot();
  });
});
