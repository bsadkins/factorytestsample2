import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { App, Stack } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as s3assets from 'aws-cdk-lib/aws-s3-assets';
import { codeInSubdir } from '../../lib/bundling';
import { BuiltApp, buildDev, CDK_CONTEXT, REPO_ROOT, refId, resources, solutionFunctions } from './helpers';

const TEMPLATES_DIR = path.join(REPO_ROOT, 'src', 'templates');

/** Source directory of the asset behind `<stack>/<constructPath>/Code` (bundling is skipped in `build`). */
function assetSource(stack: Stack, constructPath: string): string {
  const asset = stack.node.findChild(constructPath.split('/')[0]);
  const code = constructPath
    .split('/')
    .slice(1)
    .reduce((scope, id) => scope.node.findChild(id), asset)
    .node.findChild('Code');
  if (!(code instanceof s3assets.Asset)) throw new Error(`${constructPath}/Code is not an S3 asset`);
  return path.resolve(code.assetPath);
}

/** Synthesise a layer built with the real bundling from `dir`, and return its S3 key and staged directory. */
function bundleTemplatesLayer(dir: string): { s3Key: string; staged: string } {
  const app = new App({ analyticsReporting: false, context: CDK_CONTEXT });
  const stack = new Stack(app, 'TemplatesLayer', { env: { account: '123456789012', region: 'us-east-1' } });
  const layer = new lambda.LayerVersion(stack, 'Templates', { code: codeInSubdir(dir, 'templates') });
  const [resource] = Object.values(Template.fromStack(stack).findResources('AWS::Lambda::LayerVersion'));
  const asset = layer.node.findChild('Code') as s3assets.Asset;
  return { s3Key: resource.Properties.Content.S3Key as string, staged: path.join(app.outdir, asset.assetPath) };
}

describe('prompt templates layer', () => {
  let workDir: string;
  let copy: string;

  beforeEach(() => {
    workDir = fs.mkdtempSync(path.join(os.tmpdir(), 'case-insights-templates-'));
    copy = path.join(workDir, 'templates');
    fs.cpSync(TEMPLATES_DIR, copy, { recursive: true });
  });

  afterEach(() => {
    fs.rmSync(workDir, { recursive: true, force: true });
  });

  test('packages src/templates under templates/ (mounted at /opt/templates)', () => {
    const { staged } = bundleTemplatesLayer(copy);
    for (const file of fs.readdirSync(TEMPLATES_DIR)) {
      expect(fs.readFileSync(path.join(staged, 'templates', file), 'utf-8')).toBe(fs.readFileSync(path.join(TEMPLATES_DIR, file), 'utf-8'));
    }
  });

  test('the asset hash depends only on template content', () => {
    const original = bundleTemplatesLayer(copy).s3Key;
    expect(bundleTemplatesLayer(copy).s3Key).toBe(original);
    expect(bundleTemplatesLayer(TEMPLATES_DIR).s3Key).toBe(original);
  });

  test('changing a template changes the asset hash, so cdk deploy publishes a new layer version', () => {
    const original = bundleTemplatesLayer(copy).s3Key;
    const file = path.join(copy, 'summary-template.txt');
    const text = fs.readFileSync(file, 'utf-8');

    fs.writeFileSync(file, `${text}\nOne more instruction.\n`);
    const changed = bundleTemplatesLayer(copy).s3Key;
    expect(changed).not.toBe(original);

    fs.writeFileSync(file, text);
    expect(bundleTemplatesLayer(copy).s3Key).toBe(original);

    fs.writeFileSync(path.join(copy, 'new-template.txt'), 'A new prompt.');
    expect(bundleTemplatesLayer(copy).s3Key).not.toBe(original);
  });
});

describe('layers in the stacks', () => {
  const built: BuiltApp = buildDev();
  const { names, stacks } = built;

  test.each([
    ['core', 'Layers/Templates', TEMPLATES_DIR],
    ['core', 'Layers/Common', path.join(REPO_ROOT, 'src', 'lambda', 'common')],
    ['core', 'Layers/Dependencies', path.join(REPO_ROOT, 'src', 'layers', 'dependencies')],
    ['mcp', 'Layers/Templates', TEMPLATES_DIR],
    ['mcp', 'Layers/Common', path.join(REPO_ROOT, 'src', 'lambda', 'common')],
  ] as const)('%s %s is built from its source directory', (stackKey, constructPath, source) => {
    expect(assetSource(stacks[stackKey]!, constructPath)).toBe(source);
  });

  test('the templates layer is published per deployment and attached to the three prompt functions', () => {
    const layers = resources(stacks.core, 'AWS::Lambda::LayerVersion');
    const [templatesId, templatesLayer] = Object.entries(layers).find(([, l]) => l.Properties.LayerName === `CaseInsights-Templates-${names.id}`)!;
    expect(templatesLayer.Properties.CompatibleRuntimes).toEqual(['python3.12']);
    const withTemplates = solutionFunctions(built)
      .filter((f) => f.stack === stacks.core)
      .filter((f) => (f.resource.Properties.Layers as unknown[]).some((l) => refId(l) === templatesId))
      .map((f) => f.resource.Properties.FunctionName)
      .sort();
    expect(withTemplates).toEqual(['CaseSummary', 'RCAAnalysis', 'LifecycleAnalysis'].map((n) => names.functionName(n)).sort());
    for (const fn of solutionFunctions(built)) {
      expect(fn.resource.Properties.Environment.Variables.TEMPLATES_DIR).toBe('/opt/templates');
    }
  });
});
