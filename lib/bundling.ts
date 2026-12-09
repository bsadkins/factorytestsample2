import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as path from 'path';
import { DockerImage, ILocalBundling } from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';

export const REPO_ROOT = path.join(__dirname, '..');
export const LAMBDA_RUNTIME = lambda.Runtime.PYTHON_3_12;
export const LAMBDA_ARCHITECTURE = lambda.Architecture.ARM_64;
const PIP_PLATFORM = 'manylinux2014_aarch64';
const IGNORED = ['**/__pycache__', '**/*.pyc', '.pytest_cache', '.mypy_cache'];

function copyFiltered(source: string, destination: string): void {
  fs.cpSync(source, destination, {
    recursive: true,
    filter: (src) => !src.includes('__pycache__') && !src.endsWith('.pyc'),
  });
}

/**
 * Package `sourceDir` so its contents appear under `subdir/` in the asset. Bundles locally
 * (plain file copy, no Docker needed) and falls back to the SAM build image if that fails.
 */
export function codeInSubdir(sourceDir: string, subdir: string): lambda.Code {
  const local: ILocalBundling = {
    tryBundle(outputDir: string): boolean {
      try {
        copyFiltered(sourceDir, path.join(outputDir, subdir));
        return true;
      } catch {
        return false;
      }
    },
  };
  return lambda.Code.fromAsset(sourceDir, {
    exclude: IGNORED,
    bundling: {
      image: LAMBDA_RUNTIME.bundlingImage,
      local,
      command: ['bash', '-c', `mkdir -p /asset-output/${subdir} && cp -R /asset-input/. /asset-output/${subdir}/`],
    },
  });
}

/**
 * Install hashed, pinned requirements into `python/` for a Lambda layer. Uses the local Python's
 * pip with a target platform (no Docker needed); falls back to the SAM build image.
 */
export function pipLayerCode(requirementsDir: string): lambda.Code {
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
  const local: ILocalBundling = {
    tryBundle(outputDir: string): boolean {
      const python = process.env.CASE_INSIGHTS_PYTHON ?? 'python3';
      try {
        execFileSync(python, pipArgs(path.join(requirementsDir, 'requirements.txt'), path.join(outputDir, 'python')), {
          stdio: 'inherit',
        });
        return true;
      } catch {
        return false;
      }
    },
  };
  return lambda.Code.fromAsset(requirementsDir, {
    exclude: ['*.in'],
    bundling: {
      image: LAMBDA_RUNTIME.bundlingImage ?? DockerImage.fromRegistry('public.ecr.aws/sam/build-python3.12'),
      local,
      command: ['bash', '-c', ['python', ...pipArgs('/asset-input/requirements.txt', '/asset-output/python')].join(' ')],
    },
  });
}
