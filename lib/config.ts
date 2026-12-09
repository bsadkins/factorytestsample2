import * as fs from 'fs';
import * as path from 'path';

/**
 * Approved Bedrock models. `cdk synth` rejects any other `bedrockModelId`.
 * Product IDs come from the Bedrock model cards and scope the Marketplace subscription permissions.
 */
export const APPROVED_MODELS = {
  'global.anthropic.claude-haiku-4-5-20251001-v1:0': {
    foundationModelId: 'anthropic.claude-haiku-4-5-20251001-v1:0',
    marketplaceProductId: 'prod-xdkflymybwmvi',
  },
  'global.anthropic.claude-sonnet-4-5-20250929-v1:0': {
    foundationModelId: 'anthropic.claude-sonnet-4-5-20250929-v1:0',
    marketplaceProductId: 'prod-mxcfnwvpd6kb4',
  },
} as const;

export type ApprovedModelId = keyof typeof APPROVED_MODELS;
export type DeploymentEnvironment = 'dev' | 'prod';

export const DEFAULT_MODEL_ID: ApprovedModelId = 'global.anthropic.claude-haiku-4-5-20251001-v1:0';

/** CloudWatch Logs accepts only these retention periods (days). */
export const VALID_LOG_RETENTION_DAYS = [
  1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653,
] as const;

export interface Schedules {
  /** EventBridge Scheduler expression for the Account Lookup run (UTC). */
  readonly accountLookup: string;
  /** EventBridge Scheduler expression for the Case Cleanup run (UTC). */
  readonly cleanup: string;
  /** Glue cron expression for the partition crawler (UTC). */
  readonly crawler: string;
}

export interface CaseInsightsConfig {
  readonly uniqueId: string;
  readonly orgId: string;
  readonly managementAccountId: string;
  readonly region: string;
  readonly environment: DeploymentEnvironment;
  readonly enableAnalytics: boolean;
  readonly enableMcp: boolean;
  readonly memberRoleTargets: string[];
  readonly memberRoleName: string;
  readonly bedrockModelId: ApprovedModelId;
  readonly bedrockMaxTokens: number;
  readonly bedrockMaxConcurrency: number;
  readonly lookbackMonths: number;
  readonly rawRetentionDays: number;
  readonly processedIaTransitionDays: number;
  readonly logRetentionDays: number;
  readonly alarmEmail?: string;
  readonly mcpAllowedPrincipals: string[];
  readonly schedules: Schedules;
  readonly dlqMaxReceiveCount: number;
  readonly athenaBytesScannedCutoffBytes: number;
  readonly cleanupStaleAfterHours: number;
  readonly failedRetentionDays: number;
  readonly supportApiRegion: string;
  readonly mcpThrottleRateLimit: number;
  readonly mcpThrottleBurstLimit: number;
  readonly mcpWafRateLimit: number;
  readonly mcpAuthFailureAlarmThreshold: number;
}

/** Defaults applied to optional fields. Required fields have no default. */
export const CONFIG_DEFAULTS = {
  enableAnalytics: true,
  enableMcp: false,
  memberRoleName: 'Support-Case-Analysis-Role',
  bedrockModelId: DEFAULT_MODEL_ID,
  bedrockMaxTokens: 1000,
  bedrockMaxConcurrency: 2,
  lookbackMonths: 12,
  rawRetentionDays: 90,
  processedIaTransitionDays: 90,
  logRetentionDays: 90,
  mcpAllowedPrincipals: [] as string[],
  schedules: {
    accountLookup: 'cron(0 0 * * ? *)',
    cleanup: 'cron(0 22 * * ? *)',
    crawler: 'cron(0 9 * * ? *)',
  },
  dlqMaxReceiveCount: 3,
  athenaBytesScannedCutoffBytes: 1_073_741_824,
  cleanupStaleAfterHours: 12,
  failedRetentionDays: 14,
  supportApiRegion: 'us-east-1',
  mcpThrottleRateLimit: 10,
  mcpThrottleBurstLimit: 20,
  mcpWafRateLimit: 300,
  mcpAuthFailureAlarmThreshold: 10,
};

const KNOWN_FIELDS = new Set<string>([
  '$schema',
  'uniqueId',
  'orgId',
  'managementAccountId',
  'region',
  'environment',
  'memberRoleTargets',
  ...Object.keys(CONFIG_DEFAULTS),
  'alarmEmail',
]);

export class ConfigValidationError extends Error {
  constructor(
    public readonly source: string,
    public readonly problems: string[],
  ) {
    super(`Invalid Case Insights configuration (${source}):\n  - ${problems.join('\n  - ')}`);
    this.name = 'ConfigValidationError';
  }
}

type Raw = Record<string, unknown>;

function isInt(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value);
}

/**
 * Validate a raw config object and apply defaults. Collects every problem before throwing, so a
 * single synth run reports all of them.
 */
export function validateConfig(raw: unknown, source = 'config'): CaseInsightsConfig {
  const problems: string[] = [];
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) {
    throw new ConfigValidationError(source, ['configuration must be a JSON object']);
  }
  const input = raw as Raw;
  for (const key of Object.keys(input)) {
    if (!KNOWN_FIELDS.has(key)) problems.push(`unknown field "${key}"`);
  }
  const value = <T>(key: string, fallback?: T): T => (key in input ? input[key] : fallback) as T;

  const str = (key: string, pattern: RegExp, hint: string, fallback?: string): string => {
    const v = value<unknown>(key, fallback);
    if (typeof v !== 'string' || !pattern.test(v)) problems.push(`${key} must be ${hint} (got ${JSON.stringify(v)})`);
    return v as string;
  };
  const bool = (key: string, fallback: boolean): boolean => {
    const v = value<unknown>(key, fallback);
    if (typeof v !== 'boolean') problems.push(`${key} must be true or false`);
    return v as boolean;
  };
  const int = (key: string, fallback: number, min: number, max: number): number => {
    const v = value<unknown>(key, fallback);
    if (!isInt(v) || v < min || v > max) problems.push(`${key} must be an integer from ${min} to ${max} (got ${JSON.stringify(v)})`);
    return v as number;
  };
  const list = (key: string, fallback: string[], pattern: RegExp, hint: string): string[] => {
    const v = value<unknown>(key, fallback);
    if (!Array.isArray(v) || v.some((item) => typeof item !== 'string' || !pattern.test(item))) {
      problems.push(`${key} must be a list of ${hint}`);
      return [];
    }
    return v as string[];
  };

  const environment = value<unknown>('environment');
  if (environment !== 'dev' && environment !== 'prod') problems.push('environment must be "dev" or "prod"');

  const scheduleExpression = /^(cron|rate)\(.+\)$/;
  const rawSchedules = value<Raw>('schedules', CONFIG_DEFAULTS.schedules);
  const schedules: Schedules = {
    accountLookup: (rawSchedules?.accountLookup as string) ?? CONFIG_DEFAULTS.schedules.accountLookup,
    cleanup: (rawSchedules?.cleanup as string) ?? CONFIG_DEFAULTS.schedules.cleanup,
    crawler: (rawSchedules?.crawler as string) ?? CONFIG_DEFAULTS.schedules.crawler,
  };
  for (const [name, expression] of Object.entries(schedules)) {
    if (typeof expression !== 'string' || !scheduleExpression.test(expression)) {
      problems.push(`schedules.${name} must be a cron(...) or rate(...) expression`);
    }
  }
  if (!/^cron\(.+\)$/.test(schedules.crawler)) problems.push('schedules.crawler must be a cron(...) expression');

  const bedrockModelId = value<string>('bedrockModelId', CONFIG_DEFAULTS.bedrockModelId);
  if (!(bedrockModelId in APPROVED_MODELS)) {
    problems.push(`bedrockModelId must be one of: ${Object.keys(APPROVED_MODELS).join(', ')} (got ${JSON.stringify(bedrockModelId)})`);
  }

  const logRetentionDays = value<number>('logRetentionDays', CONFIG_DEFAULTS.logRetentionDays);
  if (!(VALID_LOG_RETENTION_DAYS as readonly number[]).includes(logRetentionDays)) {
    problems.push(`logRetentionDays must be one of ${VALID_LOG_RETENTION_DAYS.join(', ')}`);
  }

  const alarmEmail = value<string | undefined>('alarmEmail');
  if (alarmEmail !== undefined && (typeof alarmEmail !== 'string' || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(alarmEmail))) {
    problems.push('alarmEmail must be an email address');
  }
  if (environment === 'prod' && !alarmEmail) problems.push('alarmEmail is required when environment is "prod"');

  const config: CaseInsightsConfig = {
    uniqueId: str('uniqueId', /^[a-z0-9]{3,12}$/, '3-12 lowercase letters or digits'),
    orgId: str('orgId', /^o-[a-z0-9]{10,32}$/, 'an Organization ID such as o-abc123def4'),
    managementAccountId: str('managementAccountId', /^\d{12}$/, 'a 12-digit account ID'),
    region: str('region', /^[a-z]{2}(-gov)?-[a-z]+-\d$/, 'an AWS Region such as us-east-1'),
    environment: environment as DeploymentEnvironment,
    enableAnalytics: bool('enableAnalytics', CONFIG_DEFAULTS.enableAnalytics),
    enableMcp: bool('enableMcp', CONFIG_DEFAULTS.enableMcp),
    memberRoleTargets: list(
      'memberRoleTargets',
      [],
      /^(r-[0-9a-z]{4,32}|ou-[0-9a-z]{4,32}-[a-z0-9]{8,32})$/,
      'organization root IDs (r-...) or OU IDs (ou-...)',
    ),
    memberRoleName: str('memberRoleName', /^[\w+=,.@-]{1,64}$/, 'a valid IAM role name', CONFIG_DEFAULTS.memberRoleName),
    bedrockModelId: bedrockModelId as ApprovedModelId,
    bedrockMaxTokens: int('bedrockMaxTokens', CONFIG_DEFAULTS.bedrockMaxTokens, 100, 8192),
    bedrockMaxConcurrency: int('bedrockMaxConcurrency', CONFIG_DEFAULTS.bedrockMaxConcurrency, 1, 50),
    lookbackMonths: int('lookbackMonths', CONFIG_DEFAULTS.lookbackMonths, 1, 12),
    rawRetentionDays: int('rawRetentionDays', CONFIG_DEFAULTS.rawRetentionDays, 1, 3650),
    processedIaTransitionDays: int('processedIaTransitionDays', CONFIG_DEFAULTS.processedIaTransitionDays, 30, 3650),
    logRetentionDays,
    alarmEmail,
    mcpAllowedPrincipals: list(
      'mcpAllowedPrincipals',
      CONFIG_DEFAULTS.mcpAllowedPrincipals,
      /^arn:aws[a-z-]*:iam::\d{12}:(role|user)\/[\w+=,.@/-]+$/,
      // The API policy matches aws:PrincipalArn, which is the role ARN even for an assumed-role session.
      'IAM role or user ARNs (not assumed-role session ARNs)',
    ),
    schedules,
    dlqMaxReceiveCount: int('dlqMaxReceiveCount', CONFIG_DEFAULTS.dlqMaxReceiveCount, 1, 20),
    athenaBytesScannedCutoffBytes: int('athenaBytesScannedCutoffBytes', CONFIG_DEFAULTS.athenaBytesScannedCutoffBytes, 10_000_000, 1e15),
    cleanupStaleAfterHours: int('cleanupStaleAfterHours', CONFIG_DEFAULTS.cleanupStaleAfterHours, 1, 168),
    failedRetentionDays: int('failedRetentionDays', CONFIG_DEFAULTS.failedRetentionDays, 1, 14),
    supportApiRegion: str('supportApiRegion', /^[a-z]{2}(-gov)?-[a-z]+-\d$/, 'an AWS Region', CONFIG_DEFAULTS.supportApiRegion),
    mcpThrottleRateLimit: int('mcpThrottleRateLimit', CONFIG_DEFAULTS.mcpThrottleRateLimit, 1, 10000),
    mcpThrottleBurstLimit: int('mcpThrottleBurstLimit', CONFIG_DEFAULTS.mcpThrottleBurstLimit, 1, 5000),
    mcpWafRateLimit: int('mcpWafRateLimit', CONFIG_DEFAULTS.mcpWafRateLimit, 10, 2_000_000_000),
    mcpAuthFailureAlarmThreshold: int('mcpAuthFailureAlarmThreshold', CONFIG_DEFAULTS.mcpAuthFailureAlarmThreshold, 1, 100000),
  };

  if (config.memberRoleTargets.length === 0) problems.push('memberRoleTargets must list at least one root or OU ID');
  if (config.enableMcp && !config.enableAnalytics) problems.push('enableMcp requires enableAnalytics to be true');
  if (config.enableMcp && config.mcpAllowedPrincipals.length === 0) {
    problems.push('mcpAllowedPrincipals must list at least one principal when enableMcp is true');
  }
  if (config.rawRetentionDays <= config.cleanupStaleAfterHours / 24) {
    problems.push('rawRetentionDays must be longer than cleanupStaleAfterHours');
  }

  if (problems.length > 0) throw new ConfigValidationError(source, problems);
  return config;
}

/** Load and validate `config/<env>.json`. */
export function loadConfig(env: string, configDir = path.join(__dirname, '..', 'config')): CaseInsightsConfig {
  if (!/^[a-z0-9-]+$/.test(env)) throw new ConfigValidationError(env, [`invalid env name "${env}"`]);
  const file = path.join(configDir, `${env}.json`);
  if (!fs.existsSync(file)) {
    throw new ConfigValidationError(file, [`config file not found; copy config/example.json to config/${env}.json`]);
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(fs.readFileSync(file, 'utf-8'));
  } catch (error) {
    throw new ConfigValidationError(file, [`not valid JSON: ${(error as Error).message}`]);
  }
  return validateConfig(parsed, file);
}
