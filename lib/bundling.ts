import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as path from 'path';
import { BundlingOptions, ILocalBundling } from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';

export const REPO_ROOT = path.join(__dirname, '..');
export const LAMBDA_RUNTIME = lambda.Runtime.PYTHON_3_12;
export const LAMBDA_ARCHITECTURE = lambda.Architecture.ARM_64;
const PIP_PLATFORM = 'manylinux2014_aarch64';
const IGNORED = ['**/__pycache__', '**/*.pyc', '.pytest_cache', '.mypy_cache'];

export class LocalBundlingError extends Error {
  constructor(what: string, cause: unknown, hint: string) {
    super(`Local bundling of ${what} failed (Docker is not used): ${cause instanceof Error ? cause.message : String(cause)}. ${hint}`);
    this.name = 'LocalBundlingError';
  }
}

/**
 * Bundling options that only ever bundle locally. `tryBundle` either succeeds or throws, so CDK
 * never falls back to the container image; the image is set only because CDK requires one.
 */
function localOnly(local: ILocalBundling): BundlingOptions {
  return { image: LAMBDA_RUNTIME.bundlingImage, local };
}

function copyFiltered(source: string, destination: string): void {
  fs.cpSync(source, destination, {
    recursive: true,
    filter: (src) => !src.includes('__pycache__') && !src.endsWith('.pyc'),
  });
}

/** Package `sourceDir` so its contents appear under `subdir/` in the asset (plain local file copy). */
export function codeInSubdir(sourceDir: string, subdir: string): lambda.Code {
  return lambda.Code.fromAsset(sourceDir, {
    exclude: IGNORED,
    bundling: localOnly({
      tryBundle(outputDir: string): boolean {
        try {
          copyFiltered(sourceDir, path.join(outputDir, subdir));
        } catch (error) {
          throw new LocalBundlingError(path.relative(REPO_ROOT, sourceDir), error, 'Check the directory is readable.');
        }
        return true;
      },
    }),
  });
}

/**
 * Install hashed, pinned requirements into `python/` for a Lambda layer, using the local Python's
 * pip with a Linux ARM64 target platform. Set `CASE_INSIGHTS_PYTHON` to choose the interpreter.
 */
export function pipLayerCode(requirementsDir: string): lambda.Code {
  const python = (): string => process.env.CASE_INSIGHTS_PYTHON ?? 'python3';
  const pipArgs = (requirements: string, target: string): string[] => [
    '-m',
    'pip',
    'install',
    '--require-hashes',
    '--no-deps',
    '--quiet',
    '--disable-pip-version-check',
    '--platform',
    PIP_PLATFORM,
    '--implementation',
    'cp',
    '--python-version',
    '3.12',
    '--only-binary=:all:',
    '--target',
    target,
    '-r',
    requirements,
  ];
  return lambda.Code.fromAsset(requirementsDir, {
    exclude: ['*.in'],
    bundling: localOnly({
      tryBundle(outputDir: string): boolean {
        try {
          execFileSync(python(), pipArgs(path.join(requirementsDir, 'requirements.txt'), path.join(outputDir, 'python')), {
            stdio: 'inherit',
          });
        } catch (error) {
          throw new LocalBundlingError(
            path.relative(REPO_ROOT, requirementsDir),
            error,
            `Check that \`${python()} -m pip --version\` works and that PyPI is reachable ` +
              '(set CASE_INSIGHTS_PYTHON to choose the interpreter, and HTTPS_PROXY or PIP_INDEX_URL if needed).',
          );
        }
        return true;
      },
    }),
  });
}
