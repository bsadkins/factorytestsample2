import * as fs from 'fs';
import * as path from 'path';
import { App, Stack } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { CloudAssembly, SynthesisMessage, SynthesisMessageLevel } from 'aws-cdk-lib/cx-api';
import { buildCaseInsights, CaseInsightsStacks } from '../../lib/app';
import { CaseInsightsConfig, validateConfig } from '../../lib/config';
import { Names } from '../../lib/naming';

/** CloudFormation template fragments are untyped JSON. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type Json = any;

export const REPO_ROOT = path.join(__dirname, '..', '..');

/** The feature flags from cdk.json, so test synths behave like `cdk synth`. */
export const CDK_CONTEXT: Record<string, unknown> = (
  JSON.parse(fs.readFileSync(path.join(REPO_ROOT, 'cdk.json'), 'utf-8')) as { context: Record<string, unknown> }
).context;

export const HAIKU = 'global.anthropic.claude-haiku-4-5-20251001-v1:0';
export const SONNET = 'global.anthropic.claude-sonnet-4-5-20250929-v1:0';

export const TEST_ACCOUNT = '123456789012';
export const TEST_ORG = 'o-testorg1234';
export const ANALYST_ROLE = `arn:aws:iam::${TEST_ACCOUNT}:role/CaseInsightsAnalyst`;

/** Mirrors config/dev.json, with test identifiers so assertions cannot pass by coincidence. */
export const DEV_FIXTURE: Readonly<Record<string, unknown>> = {
  uniqueId: 'tstdev',
  orgId: TEST_ORG,
  managementAccountId: TEST_ACCOUNT,
  region: 'us-east-1',
  environment: 'dev',
  enableAnalytics: true,
  enableMcp: true,
  memberRoleTargets: ['r-ab12', 'ou-ab12-cdef5678'],
  memberRoleName: 'Support-Case-Analysis-Role',
  bedrockModelId: HAIKU,
  bedrockMaxTokens: 1000,
  bedrockMaxConcurrency: 2,
  lookbackMonths: 12,
  rawRetentionDays: 30,
  processedIaTransitionDays: 90,
  logRetentionDays: 30,
  mcpAllowedPrincipals: [ANALYST_ROLE],
  schedules: {
    accountLookup: 'cron(0 0 * * ? *)',
    cleanup: 'cron(0 22 * * ? *)',
    crawler: 'cron(0 9 * * ? *)',
  },
  dlqMaxReceiveCount: 3,
  athenaBytesScannedCutoffBytes: 1_073_741_824,
};

/**
 * Mirrors config/prod.json. Tunables differ from the dev fixture (and from the defaults) so the
 * tests prove each value flows from config into the template.
 */
export const PROD_FIXTURE: Readonly<Record<string, unknown>> = {
  ...DEV_FIXTURE,
  uniqueId: 'tstprod',
  environment: 'prod',
  alarmEmail: 'cloud-ops@example.com',
  bedrockModelId: SONNET,
  bedrockMaxConcurrency: 4,
  rawRetentionDays: 90,
  logRetentionDays: 90,
  dlqMaxReceiveCount: 5,
  athenaBytesScannedCutoffBytes: 5_368_709_120,
  mcpThrottleRateLimit: 15,
  mcpThrottleBurstLimit: 30,
  mcpWafRateLimit: 500,
};

export interface BuiltApp {
  readonly app: App;
  readonly config: CaseInsightsConfig;
  readonly names: Names;
  readonly stacks: CaseInsightsStacks;
  /** Every stack that was created, in creation order. */
  readonly all: Stack[];
  /** The assembly from the app's first (and only) synthesis. */
  readonly assembly: CloudAssembly;
}

/**
 * A test App with the cdk.json feature flags. Bundling is skipped (`aws:cdk:bundling-stacks: []`),
 * so tests need neither pip nor Docker and run quickly; CDK then gives each bundled asset a hash
 * derived from its construct path, and the asset's staged path is its source directory.
 */
export function testApp(context: Record<string, unknown> = {}): App {
  return new App({
    analyticsReporting: false,
    context: { ...CDK_CONTEXT, 'aws:cdk:bundling-stacks': [], ...context },
  });
}

const builds = new Map<string, BuiltApp>();

/**
 * Validate `raw`, build every Case Insights stack and synthesise the app once, like `cdk synth`.
 * Builds are cached per distinct config within a test file.
 *
 * cdk-nag findings are read from this first synthesis. `Annotations.fromStack` is deliberately
 * not used: it forces a re-synthesis, and on a second pass cdk-nag sees cross-stack references
 * already rewritten to `Fn::ImportValue`, so its findings no longer match what `cdk synth` reports.
 */
export function build(raw: Readonly<Record<string, unknown>>, customise?: (stacks: CaseInsightsStacks) => void): BuiltApp {
  const cacheKey = JSON.stringify(raw);
  const cached = customise ? undefined : builds.get(cacheKey);
  if (cached) return cached;
  const config = validateConfig(raw, 'test fixture');
  const app = testApp();
  const stacks = buildCaseInsights(app, config);
  customise?.(stacks);
  const all = [stacks.core, stacks.memberRole, stacks.analytics, stacks.mcp].filter((s): s is NonNullable<typeof s> => !!s);
  const assembly = app.synth();
  const built: BuiltApp = { app, config, names: new Names(config), stacks, all, assembly };
  if (!customise) builds.set(cacheKey, built);
  return built;
}

export const buildDev = (overrides: Record<string, unknown> = {}): BuiltApp => build({ ...DEV_FIXTURE, ...overrides });
export const buildProd = (overrides: Record<string, unknown> = {}): BuiltApp => build({ ...PROD_FIXTURE, ...overrides });

export const ENVIRONMENTS: Array<[string, () => BuiltApp]> = [
  ['dev', () => buildDev()],
  ['prod', () => buildProd()],
];

const templates = new WeakMap<Stack, Template>();

/** The synthesised template (reuses the cached assembly; never re-synthesises). */
export function templateOf(stack: Stack): Template {
  let template = templates.get(stack);
  if (!template) {
    template = Template.fromStack(stack);
    templates.set(stack, template);
  }
  return template;
}

/** cdk-nag findings at `level` for one stack, from the first synthesis. */
export function nagFindings(built: BuiltApp, stack: Stack, level: SynthesisMessageLevel): SynthesisMessage[] {
  return built.assembly
    .getStackArtifact(stack.artifactId)
    .messages.filter((m) => m.level === level && /AwsSolutions-/.test(String(m.entry.data)));
}

/** Unsuppressed cdk-nag AwsSolutions errors (the findings that fail `npm run synth`). */
export function nagErrors(built: BuiltApp, stack: Stack): string[] {
  return nagFindings(built, stack, SynthesisMessageLevel.ERROR).map((m) => `${m.id}: ${String(m.entry.data)}`);
}

export interface Resource {
  readonly Type: string;
  readonly Properties: Json;
  readonly DeletionPolicy?: string;
  readonly UpdateReplacePolicy?: string;
  readonly DependsOn?: string[];
}

export function resources(stack: Stack, type: string): Record<string, Resource> {
  return templateOf(stack).findResources(type) as Record<string, Resource>;
}

export interface Located {
  readonly stack: Stack;
  readonly id: string;
  readonly resource: Resource;
}

/** Every resource of `type` across `stacks`, with the stack and logical ID of each. */
export function resourcesAcross(stacks: Stack[], type: string): Located[] {
  return stacks.flatMap((stack) => Object.entries(resources(stack, type)).map(([id, resource]) => ({ stack, id, resource })));
}

/** The logical ID a `{ Ref }` or `{ Fn::GetAtt }` value points at. */
export function refId(value: unknown): string | undefined {
  if (typeof value !== 'object' || value === null) return undefined;
  const v = value as { Ref?: string; 'Fn::GetAtt'?: [string, string] };
  return v.Ref ?? v['Fn::GetAtt']?.[0];
}

/**
 * Resolve `value` (used in `stack`) to the stack and logical ID it references, following
 * cross-stack `Fn::ImportValue` to the exporting stack's output.
 */
export function resolveRef(built: BuiltApp, stack: Stack, value: unknown): { stack: Stack; id: string } | undefined {
  const direct = refId(value);
  if (direct) return { stack, id: direct };
  const importName = (value as { 'Fn::ImportValue'?: unknown } | null)?.['Fn::ImportValue'];
  if (typeof importName !== 'string') return undefined;
  for (const exporter of built.all) {
    const outputs = (templateOf(exporter).toJSON().Outputs ?? {}) as Record<string, Json>;
    for (const output of Object.values(outputs)) {
      if (output.Export?.Name === importName) {
        const id = refId(output.Value);
        return id ? { stack: exporter, id } : undefined;
      }
    }
  }
  return undefined;
}

/** True when `value` (used in `stack`) references resource `id` in `target`, directly or through an import. */
export function pointsTo(built: BuiltApp, stack: Stack, value: unknown, target: Stack, id: string): boolean {
  const resolved = resolveRef(built, stack, value);
  return resolved?.stack === target && resolved.id === id;
}

/** Logical ID of the single customer-managed KMS key (in the core stack). */
export function keyId(built: BuiltApp): string {
  const ids = Object.keys(resources(built.stacks.core, 'AWS::KMS::Key'));
  if (ids.length !== 1) throw new Error(`expected exactly one KMS key in the core stack, found ${ids.length}`);
  return ids[0];
}

export function usesSolutionKey(built: BuiltApp, stack: Stack, value: unknown): boolean {
  return pointsTo(built, stack, value, built.stacks.core, keyId(built));
}

/**
 * Render a CloudFormation string expression for comparison: `Ref` becomes `${Name}`, `Fn::GetAtt`
 * becomes `${Id.Attr}`, `Fn::ImportValue` becomes `${Import:Name}` and `Fn::Join` is joined.
 */
export function renderString(value: unknown): string {
  if (typeof value === 'string') return value;
  const v = value as Json;
  if (v && typeof v === 'object') {
    if ('Ref' in v) return `\${${v.Ref}}`;
    if ('Fn::GetAtt' in v) return `\${${(v['Fn::GetAtt'] as string[]).join('.')}}`;
    if ('Fn::ImportValue' in v) return `\${Import:${renderString(v['Fn::ImportValue'])}}`;
    if ('Fn::Join' in v) {
      const [separator, parts] = v['Fn::Join'] as [string, unknown[]];
      return parts.map(renderString).join(separator);
    }
  }
  return JSON.stringify(value);
}

/**
 * Parse a JSON document that CDK rendered as `{ Fn::Join: ['', [...]] }` because it contains
 * tokens (state machine definitions, StackSet template bodies, dashboards). Tokens that fill a
 * whole JSON string value are restored as their CloudFormation intrinsic; tokens inside a longer
 * string are left as `__TOKEN_<n>__` placeholders.
 */
export function parseJoinedJson(value: unknown): Json {
  if (typeof value === 'string') return JSON.parse(value);
  const join = (value as { 'Fn::Join'?: [string, unknown[]] })['Fn::Join'];
  if (!join || join[0] !== '') throw new Error(`expected a JSON string or Fn::Join, got ${JSON.stringify(value)}`);
  const tokens: unknown[] = [];
  const text = join[1].map((part) => (typeof part === 'string' ? part : `__TOKEN_${tokens.push(part) - 1}__`)).join('');
  return JSON.parse(text, (_key, v: unknown) => {
    const match = typeof v === 'string' ? /^__TOKEN_(\d+)__$/.exec(v) : null;
    return match ? tokens[Number(match[1])] : v;
  });
}

export const asArray = <T>(value: T | T[] | undefined): T[] => (value === undefined ? [] : Array.isArray(value) ? value : [value]);

/** Every IAM policy statement granted to a role, from inline policies and AWS::IAM::Policy resources. */
export function roleStatements(stack: Stack, roleLogicalId: string): Json[] {
  const role = resources(stack, 'AWS::IAM::Role')[roleLogicalId];
  if (!role) throw new Error(`role ${roleLogicalId} not found in ${stack.stackName}`);
  const statements: Json[] = [];
  for (const policy of role.Properties.Policies ?? []) statements.push(...policy.PolicyDocument.Statement);
  for (const policy of Object.values(resources(stack, 'AWS::IAM::Policy'))) {
    if ((policy.Properties.Roles ?? []).some((r: unknown) => refId(r) === roleLogicalId)) {
      statements.push(...policy.Properties.PolicyDocument.Statement);
    }
  }
  return statements;
}

/** The solution's Lambda functions: every function with an explicit `Lambda-<Name>-<id>` name. */
export function solutionFunctions(built: BuiltApp): Located[] {
  return resourcesAcross(built.all, 'AWS::Lambda::Function').filter((f) => typeof f.resource.Properties.FunctionName === 'string');
}

const ASSET_HASH = /[0-9a-f]{64}/g;

/**
 * Snapshot normalisation. Asset hashes (Lambda code and layer `S3Key`s) change whenever a Lambda
 * source file, dependency pin or prompt template changes, which would churn the snapshots on every
 * code change. Every 64-hex-digit SHA-256 is replaced with a fixed placeholder, so the snapshots
 * record infrastructure only; asset contents are covered by the layer tests and by `cdk synth`.
 */
export function normaliseForSnapshot(template: unknown): unknown {
  return JSON.parse(
    JSON.stringify(template, (_key, value: unknown) => (typeof value === 'string' ? value.replace(ASSET_HASH, '<asset-hash>') : value)),
  );
}
