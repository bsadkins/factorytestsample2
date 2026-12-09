#!/usr/bin/env node
import 'source-map-support/register';
import { App } from 'aws-cdk-lib';
import { buildCaseInsights } from '../lib/app';
import { loadConfig } from '../lib/config';

const app = new App();
const env = (app.node.tryGetContext('env') as string | undefined) ?? 'dev';
buildCaseInsights(app, loadConfig(env));
