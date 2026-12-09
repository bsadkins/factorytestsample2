import { CfnOutput, Stack, StackProps } from 'aws-cdk-lib';
import * as kms from 'aws-cdk-lib/aws-kms';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { McpServer } from '../constructs/mcp-server';
import { CaseInsightsLayers } from '../constructs/python-function';

export interface CaseInsightsMcpStackProps extends StackProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly processedBucketName: string;
  readonly athenaResultsBucketName: string;
  readonly databaseName: string;
  readonly tableName: string;
  readonly workgroupName: string;
}

/** API Gateway and the MCP Lambda (optional, `enableMcp`; requires the Analytics stack). */
export class CaseInsightsMcpStack extends Stack {
  readonly mcp: McpServer;

  constructor(scope: Construct, id: string, props: CaseInsightsMcpStackProps) {
    super(scope, id, props);
    const layers = new CaseInsightsLayers(this, 'Layers', { config: props.config });
    this.mcp = new McpServer(this, 'Mcp', { ...props, layers });
    new CfnOutput(this, 'McpServerUrl', { value: this.mcp.endpointUrl, description: 'Set MCP_SERVER_URL to this value' });
    new CfnOutput(this, 'McpApiId', { value: this.mcp.api.restApiId });
    new CfnOutput(this, 'WebAclArn', { value: this.mcp.webAcl.attrArn });
  }
}
