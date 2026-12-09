import processedRecord from '../../src/lambda/common/processed_record_fields.json';
import { ENVIRONMENTS, renderString, resolveRef, resources, usesSolutionKey } from './helpers';

describe.each(ENVIRONMENTS)('%s analytics', (_env, make) => {
  const built = make();
  const { config, names, stacks } = built;
  const analytics = stacks.analytics!;
  const processedBucketId = Object.entries(resources(stacks.core, 'AWS::S3::Bucket')).find(
    ([, b]) => b.Properties.BucketName === names.bucketName('processed'),
  )![0];

  describe('Athena workgroup', () => {
    const workgroups = Object.values(resources(analytics, 'AWS::Athena::WorkGroup'));
    const configuration = workgroups[0].Properties.WorkGroupConfiguration;

    test('is named CaseInsights-<id> and enforces its configuration', () => {
      expect(workgroups).toHaveLength(1);
      expect(workgroups[0].Properties.Name).toBe(names.athenaWorkgroup);
      expect(configuration.EnforceWorkGroupConfiguration).toBe(true);
    });

    test('encrypts results with the solution KMS key', () => {
      const encryption = configuration.ResultConfiguration.EncryptionConfiguration;
      expect(encryption.EncryptionOption).toBe('SSE_KMS');
      expect(usesSolutionKey(built, analytics, encryption.KmsKey)).toBe(true);
    });

    test('writes results to the Athena results bucket', () => {
      const [resultsId] = Object.keys(resources(analytics, 'AWS::S3::Bucket'));
      expect(renderString(configuration.ResultConfiguration.OutputLocation)).toBe(`s3://\${${resultsId}}/results/`);
    });

    test('has the configured bytes-scanned cutoff', () => {
      expect(configuration.BytesScannedCutoffPerQuery).toBe(config.athenaBytesScannedCutoffBytes);
    });
  });

  describe('Glue catalog', () => {
    test('database is case_insights_<id>', () => {
      const [database] = Object.values(resources(analytics, 'AWS::Glue::Database'));
      expect(database.Properties.DatabaseInput.Name).toBe(names.glueDatabase);
    });

    test('case_summary uses the OpenX JSON SerDe over the processed bucket, partitioned by account and case', () => {
      const tables = Object.values(resources(analytics, 'AWS::Glue::Table'));
      expect(tables).toHaveLength(1);
      const input = tables[0].Properties.TableInput;
      expect(tables[0].Properties.DatabaseName).toBe(names.glueDatabase);
      expect(input.Name).toBe('case_summary');
      expect(input.TableType).toBe('EXTERNAL_TABLE');
      expect(input.PartitionKeys).toEqual([
        { Name: 'account_number', Type: 'string' },
        { Name: 'case_number', Type: 'string' },
      ]);
      expect(input.StorageDescriptor.SerdeInfo.SerializationLibrary).toBe('org.openx.data.jsonserde.JsonSerDe');
      const location = input.StorageDescriptor.Location['Fn::Join'][1] as unknown[];
      expect(location[0]).toBe('s3://');
      expect(resolveRef(built, analytics, location[1])).toEqual({ stack: stacks.core, id: processedBucketId });
    });

    test('columns cover every processed record field', () => {
      const [table] = Object.values(resources(analytics, 'AWS::Glue::Table'));
      const columns = (table.Properties.TableInput.StorageDescriptor.Columns as Array<{ Name: string }>).map((c) => c.Name);
      expect(columns).toEqual(processedRecord.fields.map((f: string) => f.toLowerCase()));
      expect(columns).toEqual(expect.arrayContaining(['caseid', 'displayid', 'case_summary', 'rca_category', 'lifecycle_category', 'model_id', 'prompt_version']));
    });

    test('the partition crawler runs on the configured schedule with an encrypting security configuration', () => {
      const [crawler] = Object.values(resources(analytics, 'AWS::Glue::Crawler'));
      expect(crawler.Properties).toMatchObject({
        Name: names.crawler,
        DatabaseName: names.glueDatabase,
        Schedule: { ScheduleExpression: config.schedules.crawler },
        Targets: { CatalogTargets: [{ DatabaseName: names.glueDatabase, Tables: ['case_summary'] }] },
      });
      const [securityConfiguration] = Object.values(resources(analytics, 'AWS::Glue::SecurityConfiguration'));
      expect(crawler.Properties.CrawlerSecurityConfiguration).toBe(securityConfiguration.Properties.Name);
      const encryption = securityConfiguration.Properties.EncryptionConfiguration;
      expect(encryption.CloudWatchEncryption.CloudWatchEncryptionMode).toBe('SSE-KMS');
      expect(encryption.S3Encryptions[0].S3EncryptionMode).toBe('SSE-KMS');
    });
  });
});
