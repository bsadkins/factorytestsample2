import { Stack } from 'aws-cdk-lib';
import { buildDev, resources } from './helpers';

describe('optional stacks', () => {
  test('enableAnalytics=false creates neither the Analytics nor the MCP stack', () => {
    const built = buildDev({ enableAnalytics: false, enableMcp: false });
    expect(built.stacks.analytics).toBeUndefined();
    expect(built.stacks.mcp).toBeUndefined();
    const stackNames = built.app.node.children.filter(Stack.isStack).map((s) => s.stackName);
    expect(stackNames.sort()).toEqual([`CaseInsightsCoreStack-${built.config.uniqueId}`, `CaseInsightsMemberRoleStackSet-${built.config.uniqueId}`].sort());
    expect(built.assembly.stacks.map((s) => s.stackName).sort()).toEqual(stackNames.sort());
  });

  test('enableMcp=false keeps Analytics but creates no MCP stack, alarms or widgets', () => {
    const built = buildDev({ enableMcp: false });
    expect(built.stacks.analytics).toBeDefined();
    expect(built.stacks.mcp).toBeUndefined();
    const stackNames = built.app.node.children.filter(Stack.isStack).map((s) => s.stackName);
    expect(stackNames).not.toContain(`CaseInsightsMcpStack-${built.config.uniqueId}`);
    expect(stackNames).toContain(`CaseInsightsAnalyticsStack-${built.config.uniqueId}`);

    const alarmNames = Object.values(resources(built.stacks.core, 'AWS::CloudWatch::Alarm')).map((a) => a.Properties.AlarmName as string);
    expect(alarmNames.filter((n) => n.includes('Mcp'))).toEqual([]);
    const [dashboard] = Object.values(resources(built.stacks.core, 'AWS::CloudWatch::Dashboard'));
    expect(JSON.stringify(dashboard.Properties.DashboardBody)).not.toContain('MCP');
  });

  test('with MCP on, the MCP stack depends on Analytics and the Analytics stack on Core', () => {
    const built = buildDev();
    expect(built.stacks.mcp!.dependencies).toContain(built.stacks.analytics);
    expect(built.stacks.analytics!.dependencies).toContain(built.stacks.core);
    expect(built.stacks.memberRole.dependencies).toContain(built.stacks.core);
  });
});
