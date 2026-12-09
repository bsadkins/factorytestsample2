import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import {
  APPROVED_MODELS,
  CONFIG_DEFAULTS,
  ConfigValidationError,
  DEFAULT_MODEL_ID,
  loadConfig,
  validateConfig,
} from '../../lib/config';
import { DEV_FIXTURE, HAIKU, PROD_FIXTURE, REPO_ROOT, SONNET } from './helpers';

/** The problems `validateConfig` reports for `raw`, or [] when it is valid. */
function problems(raw: unknown): string[] {
  try {
    validateConfig(raw, 'test');
    return [];
  } catch (error) {
    if (error instanceof ConfigValidationError) return error.problems;
    throw error;
  }
}

function without(raw: Readonly<Record<string, unknown>>, field: string): Record<string, unknown> {
  const copy = { ...raw };
  delete copy[field];
  return copy;
}

const REQUIRED_ONLY = {
  uniqueId: 'min',
  orgId: 'o-testorg1234',
  managementAccountId: '123456789012',
  region: 'us-east-1',
  environment: 'dev',
  memberRoleTargets: ['r-ab12'],
};

describe('validateConfig', () => {
  test('accepts the dev and prod fixtures', () => {
    expect(problems(DEV_FIXTURE)).toEqual([]);
    expect(problems(PROD_FIXTURE)).toEqual([]);
  });

  test.each([HAIKU, SONNET])('accepts approved model %s', (bedrockModelId) => {
    expect(validateConfig({ ...DEV_FIXTURE, bedrockModelId }).bedrockModelId).toBe(bedrockModelId);
  });

  test('only Haiku 4.5 and Sonnet 4.5 global inference profiles are approved, Haiku by default', () => {
    expect(Object.keys(APPROVED_MODELS).sort()).toEqual([HAIKU, SONNET].sort());
    expect(DEFAULT_MODEL_ID).toBe(HAIKU);
  });

  test.each([
    'anthropic.claude-haiku-4-5-20251001-v1:0',
    'us.anthropic.claude-haiku-4-5-20251001-v1:0',
    'global.anthropic.claude-opus-4-1-20250805-v1:0',
    'amazon.nova-pro-v1:0',
    '',
  ])('rejects unapproved bedrockModelId %p', (bedrockModelId) => {
    expect(problems({ ...DEV_FIXTURE, bedrockModelId })).toEqual([expect.stringContaining('bedrockModelId must be one of')]);
  });

  test('rejects unknown fields', () => {
    expect(problems({ ...DEV_FIXTURE, bedrockModel: HAIKU, extra: 1 })).toEqual([
      'unknown field "bedrockModel"',
      'unknown field "extra"',
    ]);
  });

  test('requires alarmEmail in prod', () => {
    expect(problems(without(PROD_FIXTURE, 'alarmEmail'))).toEqual(['alarmEmail is required when environment is "prod"']);
    expect(problems({ ...PROD_FIXTURE, alarmEmail: '' })).toContain('alarmEmail is required when environment is "prod"');
  });

  test('alarmEmail is optional in dev but must be an email address when set', () => {
    expect(problems(DEV_FIXTURE)).toEqual([]);
    expect(problems({ ...DEV_FIXTURE, alarmEmail: 'not-an-email' })).toEqual(['alarmEmail must be an email address']);
  });

  test('rejects enableMcp without enableAnalytics', () => {
    expect(problems({ ...DEV_FIXTURE, enableAnalytics: false, enableMcp: true })).toEqual([
      'enableMcp requires enableAnalytics to be true',
    ]);
  });

  test('requires mcpAllowedPrincipals when enableMcp is on', () => {
    expect(problems({ ...DEV_FIXTURE, mcpAllowedPrincipals: [] })).toEqual([
      'mcpAllowedPrincipals must list at least one principal when enableMcp is true',
    ]);
  });

  test.each(['12345678901', '1234567890123', '12345678901a', 'abcdefghijkl', ''])('rejects managementAccountId %p', (id) => {
    expect(problems({ ...DEV_FIXTURE, managementAccountId: id })).toEqual([expect.stringContaining('managementAccountId must be a 12-digit account ID')]);
  });

  test('rejects a numeric managementAccountId (leading zeros would be lost)', () => {
    expect(problems({ ...DEV_FIXTURE, managementAccountId: 123456789012 })).toEqual([
      expect.stringContaining('managementAccountId must be a 12-digit account ID'),
    ]);
  });

  test('rejects mcpAllowedPrincipals with malformed account IDs', () => {
    expect(problems({ ...DEV_FIXTURE, mcpAllowedPrincipals: ['arn:aws:iam::12345:role/Analyst'] })).toContain(
      'mcpAllowedPrincipals must be a list of IAM role or user ARNs (not assumed-role session ARNs)',
    );
  });

  test('rejects assumed-role session ARNs, which the API policy (aws:PrincipalArn) never matches', () => {
    expect(
      problems({ ...DEV_FIXTURE, mcpAllowedPrincipals: ['arn:aws:sts::111111111111:assumed-role/Analyst/session'] }),
    ).toContain('mcpAllowedPrincipals must be a list of IAM role or user ARNs (not assumed-role session ARNs)');
  });

  test.each([0, 2, 45, 91, 10000, -1, 1.5, '90'])('rejects logRetentionDays %p', (logRetentionDays) => {
    expect(problems({ ...DEV_FIXTURE, logRetentionDays })).toEqual([expect.stringContaining('logRetentionDays must be one of')]);
  });

  test.each([1, 30, 90, 365, 3653])('accepts CloudWatch retention period %p', (logRetentionDays) => {
    expect(problems({ ...DEV_FIXTURE, logRetentionDays })).toEqual([]);
  });

  test('rejects empty or malformed memberRoleTargets', () => {
    expect(problems({ ...DEV_FIXTURE, memberRoleTargets: [] })).toEqual(['memberRoleTargets must list at least one root or OU ID']);
    expect(problems({ ...DEV_FIXTURE, memberRoleTargets: ['123456789012'] })).toContain(
      'memberRoleTargets must be a list of organization root IDs (r-...) or OU IDs (ou-...)',
    );
    expect(problems(without(DEV_FIXTURE, 'memberRoleTargets'))).toEqual(['memberRoleTargets must list at least one root or OU ID']);
  });

  test.each([
    ['orgId', '123'],
    ['uniqueId', 'Has-Upper'],
    ['uniqueId', 'waytoolongforanid'],
    ['region', 'useast1'],
    ['environment', 'staging'],
    ['enableAnalytics', 'yes'],
    ['bedrockMaxTokens', 99],
    ['bedrockMaxConcurrency', 0],
    ['lookbackMonths', 13],
    ['dlqMaxReceiveCount', 0],
    ['athenaBytesScannedCutoffBytes', 1000],
  ])('rejects %s = %p', (field, value) => {
    expect(problems({ ...DEV_FIXTURE, [field]: value })).toEqual([expect.stringContaining(field)]);
  });

  test('rejects schedule expressions that are not cron/rate, and a non-cron crawler schedule', () => {
    expect(problems({ ...DEV_FIXTURE, schedules: { accountLookup: 'daily' } })).toEqual([
      'schedules.accountLookup must be a cron(...) or rate(...) expression',
    ]);
    expect(problems({ ...DEV_FIXTURE, schedules: { crawler: 'rate(1 day)' } })).toEqual(['schedules.crawler must be a cron(...) expression']);
  });

  test('reports every problem in one error', () => {
    const error = (() => {
      try {
        validateConfig({ ...PROD_FIXTURE, alarmEmail: undefined, bedrockModelId: 'x', managementAccountId: '1', memberRoleTargets: [] });
      } catch (e) {
        return e as ConfigValidationError;
      }
      throw new Error('expected validation to fail');
    })();
    expect(error).toBeInstanceOf(ConfigValidationError);
    expect(error.problems).toHaveLength(4);
    expect(error.message).toContain('Invalid Case Insights configuration');
  });

  test('rejects non-object input', () => {
    expect(problems(null)).toEqual(['configuration must be a JSON object']);
    expect(problems([DEV_FIXTURE])).toEqual(['configuration must be a JSON object']);
  });

  test('applies defaults to optional fields', () => {
    const config = validateConfig(REQUIRED_ONLY);
    expect(config).toEqual({ ...REQUIRED_ONLY, ...CONFIG_DEFAULTS, alarmEmail: undefined });
    expect(config.bedrockModelId).toBe(HAIKU);
    expect(config.bedrockMaxTokens).toBe(1000);
    expect(config.lookbackMonths).toBe(12);
    expect(config.logRetentionDays).toBe(90);
    expect(config.enableAnalytics).toBe(true);
    expect(config.enableMcp).toBe(false);
    expect(config.memberRoleName).toBe('Support-Case-Analysis-Role');
    expect(config.schedules).toEqual({
      accountLookup: 'cron(0 0 * * ? *)',
      cleanup: 'cron(0 22 * * ? *)',
      crawler: 'cron(0 9 * * ? *)',
    });
  });

  test('fills in missing schedules individually', () => {
    expect(validateConfig({ ...REQUIRED_ONLY, schedules: { cleanup: 'cron(0 3 * * ? *)' } }).schedules).toEqual({
      ...CONFIG_DEFAULTS.schedules,
      cleanup: 'cron(0 3 * * ? *)',
    });
  });
});

describe('loadConfig', () => {
  test.each(['dev', 'prod'])('the committed config/%s.json is valid', (env) => {
    const config = loadConfig(env);
    expect(config.environment).toBe(env);
  });

  test('config/example.json is valid', () => {
    expect(() => loadConfig('example')).not.toThrow();
  });

  test('rejects path-like env names and missing files', () => {
    expect(() => loadConfig('../etc')).toThrow(ConfigValidationError);
    expect(() => loadConfig('does-not-exist')).toThrow(/config file not found/);
  });

  test('rejects invalid JSON', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'case-insights-config-'));
    try {
      fs.writeFileSync(path.join(dir, 'broken.json'), '{ "uniqueId": ');
      expect(() => loadConfig('broken', dir)).toThrow(/not valid JSON/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe('config/schema.json', () => {
  const schema = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, 'config', 'schema.json'), 'utf-8')) as {
    properties: Record<string, { default?: unknown; enum?: unknown[] }>;
    required: string[];
  };

  test('lists exactly the fields validateConfig accepts', () => {
    const accepted = ['$schema', ...Object.keys(REQUIRED_ONLY), ...Object.keys(CONFIG_DEFAULTS), 'alarmEmail'];
    expect(Object.keys(schema.properties).sort()).toEqual([...new Set(accepted)].sort());
    expect(schema.required.sort()).toEqual(Object.keys(REQUIRED_ONLY).sort());
  });

  test('documents the same defaults and approved models as lib/config.ts', () => {
    for (const [field, value] of Object.entries(CONFIG_DEFAULTS)) {
      if (field === 'schedules') continue;
      expect([field, schema.properties[field].default]).toEqual([field, value]);
    }
    expect(schema.properties.bedrockModelId.enum).toEqual(Object.keys(APPROVED_MODELS));
  });
});
