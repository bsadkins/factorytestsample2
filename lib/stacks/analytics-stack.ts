import { CfnOutput, Stack, StackProps } from 'aws-cdk-lib';
import * as kms from 'aws-cdk-lib/aws-kms';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { Analytics } from '../constructs/analytics';

export interface CaseInsightsAnalyticsStackProps extends StackProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly processedBucketName: string;
  readonly accessLogsBucketName: string;
}

/** Glue catalog, partition crawler and Athena workgroup (optional, `enableAnalytics`). */
export class CaseInsightsAnalyticsStack extends Stack {
  readonly analytics: Analytics;

  constructor(scope: Construct, id: string, props: CaseInsightsAnalyticsStackProps) {
    super(scope, id, props);
    this.analytics = new Analytics(this, 'Analytics', {
      config: props.config,
      key: props.key,
      processedBucketName: props.processedBucketName,
      accessLogsBucketName: props.accessLogsBucketName,
    });
    new CfnOutput(this, 'GlueDatabaseName', { value: this.analytics.databaseName });
    new CfnOutput(this, 'GlueTableName', { value: this.analytics.tableName });
    new CfnOutput(this, 'AthenaWorkgroupName', { value: this.analytics.workgroupName });
    new CfnOutput(this, 'CrawlerName', { value: this.analytics.crawlerName });
    new CfnOutput(this, 'AthenaResultsBucketName', { value: this.analytics.resultsBucket.bucketName });
  }
}
