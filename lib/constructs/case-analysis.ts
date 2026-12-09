import { Duration, RemovalPolicy } from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambdaEventSources from 'aws-cdk-lib/aws-lambda-event-sources';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sfn from 'aws-cdk-lib/aws-stepfunctions';
import * as tasks from 'aws-cdk-lib/aws-stepfunctions-tasks';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { Names } from '../naming';
import { suppress } from '../nag';
import { grantBedrockInvoke } from './bedrock-access';
import { CaseCollection } from './case-collection';
import { CaseInsightsFunction, CaseInsightsLayers } from './python-function';

export interface CaseAnalysisProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly layers: CaseInsightsLayers;
  readonly rawBucketName: string;
  readonly processedBucketName: string;
  readonly idempotencyTable: dynamodb.ITable;
  readonly summaryQueue: sqs.IQueue;
  /** Failed cases are sent here by HandleFailure; redrive moves them back to the summary queue. */
  readonly failedCasesQueue: sqs.IQueue;
}

/** Errors that Step Functions retries with exponential backoff. */
export const TRANSIENT_BEDROCK_ERRORS = [
  'ThrottlingException',
  'ServiceUnavailableException',
  'Lambda.TooManyRequestsException',
];

/**
 * Stages 5-6: Start Step Function consumes the summary queue with limited concurrency, and the
 * CaseAnalysis state machine runs CaseSummary, RCAAnalysis, LifecycleAnalysis and
 * UpdateCaseMetadata, with HandleFailure as the Catch target of every state.
 */
export class CaseAnalysis extends Construct {
  readonly startStepFunction: CaseInsightsFunction;
  readonly caseSummary: CaseInsightsFunction;
  readonly rcaAnalysis: CaseInsightsFunction;
  readonly lifecycleAnalysis: CaseInsightsFunction;
  readonly updateCaseMetadata: CaseInsightsFunction;
  readonly handleFailure: CaseInsightsFunction;
  readonly stateMachine: sfn.StateMachine;

  constructor(scope: Construct, id: string, props: CaseAnalysisProps) {
    super(scope, id);
    const { config, key, layers } = props;
    const names = new Names(config);
    const bedrockEnv = {
      BEDROCK_MODEL_ID: config.bedrockModelId,
      BEDROCK_MAX_TOKENS: String(config.bedrockMaxTokens),
    };
    const common = { config, key, layers };

    this.caseSummary = new CaseInsightsFunction(this, 'CaseSummary', {
      ...common,
      name: 'CaseSummary',
      codeDir: 'case_summary',
      service: 'case-analysis',
      description: 'Bedrock call 1: summarises a case conversation in 600-650 characters',
      timeout: Duration.minutes(5),
      includeTemplates: true,
      reservedConcurrentExecutions: config.bedrockMaxConcurrency,
      environment: { ...bedrockEnv, RAW_BUCKET: props.rawBucketName },
    });
    this.caseSummary.allowRead(props.rawBucketName, 'account_number=*');
    grantBedrockInvoke(this.caseSummary.role, config);

    this.rcaAnalysis = new CaseInsightsFunction(this, 'RCAAnalysis', {
      ...common,
      name: 'RCAAnalysis',
      codeDir: 'rca_analysis',
      service: 'case-analysis',
      description: 'Bedrock call 2: classifies a case summary into one RCA category',
      timeout: Duration.minutes(2),
      includeTemplates: true,
      reservedConcurrentExecutions: config.bedrockMaxConcurrency,
      environment: bedrockEnv,
    });
    grantBedrockInvoke(this.rcaAnalysis.role, config);

    this.lifecycleAnalysis = new CaseInsightsFunction(this, 'LifecycleAnalysis', {
      ...common,
      name: 'LifecycleAnalysis',
      codeDir: 'lifecycle_analysis',
      service: 'case-analysis',
      description: 'Bedrock call 3: classifies a case summary into one resilience lifecycle category',
      timeout: Duration.minutes(2),
      includeTemplates: true,
      reservedConcurrentExecutions: config.bedrockMaxConcurrency,
      environment: bedrockEnv,
    });
    grantBedrockInvoke(this.lifecycleAnalysis.role, config);

    this.updateCaseMetadata = new CaseInsightsFunction(this, 'UpdateCaseMetadata', {
      ...common,
      name: 'UpdateCaseMetadata',
      codeDir: 'update_case_metadata',
      service: 'update-case-metadata',
      description: 'Writes the enriched case record to the processed bucket',
      timeout: Duration.minutes(1),
      environment: { RAW_BUCKET: props.rawBucketName, PROCESSED_BUCKET: props.processedBucketName },
    });
    this.updateCaseMetadata
      .allowRead(props.rawBucketName, 'account_number=*')
      .allowWrite(props.processedBucketName, 'account_number=*');

    this.handleFailure = new CaseInsightsFunction(this, 'HandleFailure', {
      ...common,
      name: 'HandleFailure',
      codeDir: 'handle_failure',
      service: 'handle-failure',
      description: 'Records a failed case and sends it to the failed-cases DLQ for redrive',
      timeout: Duration.minutes(1),
      environment: { RAW_BUCKET: props.rawBucketName, FAILED_CASES_QUEUE_URL: props.failedCasesQueue.queueUrl },
    });
    this.handleFailure.allowWrite(props.rawBucketName, 'account_number=*');
    props.failedCasesQueue.grantSendMessages(this.handleFailure.role);

    const handleFailure = new tasks.LambdaInvoke(this, 'HandleFailureTask', {
      stateName: 'HandleFailure',
      lambdaFunction: this.handleFailure.function,
      payloadResponseOnly: true,
      resultPath: '$.failure',
    });
    handleFailure.addRetry({ errors: ['States.ALL'], interval: Duration.seconds(5), backoffRate: 2, maxAttempts: 3 });
    const failed = new sfn.Fail(this, 'CaseAnalysisFailed', {
      stateName: 'CaseAnalysisFailed',
      error: 'CaseAnalysisFailed',
      cause: 'A task failed after retries; the case was sent to the failed-cases DLQ',
    });

    const task = (
      stateName: string,
      fn: CaseInsightsFunction,
      resultPath: string,
      payload?: Record<string, string>,
    ): tasks.LambdaInvoke => {
      const invoke = new tasks.LambdaInvoke(this, `${stateName}Task`, {
        stateName,
        lambdaFunction: fn.function,
        payloadResponseOnly: true,
        payload: payload ? sfn.TaskInput.fromObject(payload) : undefined,
        resultPath,
        taskTimeout: sfn.Timeout.duration(fn.function.timeout ?? Duration.minutes(5)),
      });
      invoke.addRetry({
        errors: TRANSIENT_BEDROCK_ERRORS,
        interval: Duration.seconds(10),
        backoffRate: 2,
        maxAttempts: 6,
        maxDelay: Duration.minutes(5),
        jitterStrategy: sfn.JitterType.FULL,
      });
      invoke.addRetry({
        errors: ['Lambda.ServiceException', 'Lambda.AWSLambdaException', 'Lambda.SdkClientException', 'States.Timeout'],
        interval: Duration.seconds(5),
        backoffRate: 2,
        maxAttempts: 3,
      });
      invoke.addCatch(handleFailure, { errors: ['States.ALL'], resultPath: '$.error' });
      return invoke;
    };

    const caseKeys = { 'accountId.$': '$.accountId', 'displayId.$': '$.displayId' };
    const definition = task('CaseSummary', this.caseSummary, '$.summary')
      .next(task('RCAAnalysis', this.rcaAnalysis, '$.rca', { ...caseKeys, 'summary.$': '$.summary.Case_Summary' }))
      .next(
        task('LifecycleAnalysis', this.lifecycleAnalysis, '$.lifecycle', {
          ...caseKeys,
          'summary.$': '$.summary.Case_Summary',
        }),
      )
      .next(task('UpdateCaseMetadata', this.updateCaseMetadata, '$.update'))
      .next(new sfn.Succeed(this, 'CaseProcessed', { stateName: 'CaseProcessed' }));
    handleFailure.next(failed);

    const logGroup = new logs.LogGroup(this, 'StateMachineLogs', {
      logGroupName: `/aws/vendedlogs/states/${names.stateMachine}`,
      retention: config.logRetentionDays as logs.RetentionDays,
      encryptionKey: key,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    this.stateMachine = new sfn.StateMachine(this, 'StateMachine', {
      stateMachineName: names.stateMachine,
      stateMachineType: sfn.StateMachineType.STANDARD,
      definitionBody: sfn.DefinitionBody.fromChainable(definition),
      timeout: Duration.minutes(45),
      tracingEnabled: true,
      // Execution data is excluded from logs because case content may contain PII.
      logs: { destination: logGroup, level: sfn.LogLevel.ALL, includeExecutionData: false },
      encryptionConfiguration: new sfn.CustomerManagedEncryptionConfiguration(key),
      comment: 'Summarises and classifies one resolved AWS Support case',
    });
    suppress(this.stateMachine, [
      {
        id: 'AwsSolutions-IAM5',
        reason:
          'Step Functions log delivery and X-Ray require Resource "*"; Lambda invoke permissions use the ":*" version suffix CDK generates; KMS data-key actions are limited to the solution key.',
      },
    ]);

    this.startStepFunction = new CaseInsightsFunction(this, 'StartStepFunction', {
      ...common,
      name: 'StartStepFunction',
      codeDir: 'start_step_function',
      service: 'start-step-function',
      description: 'Starts one CaseAnalysis execution per case, rejecting duplicates by execution name',
      timeout: CaseCollection.START_TIMEOUT,
      environment: { STATE_MACHINE_ARN: this.stateMachine.stateMachineArn },
    });
    this.startStepFunction.allowIdempotency(props.idempotencyTable);
    this.stateMachine.grantStartExecution(this.startStepFunction.role);
    this.startStepFunction.function.addEventSource(
      new lambdaEventSources.SqsEventSource(props.summaryQueue, {
        batchSize: 10,
        maxBatchingWindow: Duration.seconds(10),
        reportBatchItemFailures: true,
        maxConcurrency: Math.max(2, config.bedrockMaxConcurrency),
      }),
    );
  }
}
