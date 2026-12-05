"""Verify that the constructed databases use dedicated schema and runtime identities."""
import unittest

from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep


class SqlSchemaIdentityInfrastructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.broker = compile_bicep('apps/credential-broker/deploy/broker.bicep')
        cls.gateway = compile_bicep('apps/api-gateway/deploy/main.bicep')
        cls.portal = compile_bicep('apps/portal/deploy/main.bicep')
        cls.portal_schema = compile_bicep('apps/portal/deploy/schema-job.bicep')

    def test_broker_schema_job_grants_the_runtime_principal_using_its_schema_identity(self):
        job = next(resource for resource in self.broker['resources']
                   if resource['type'] == 'Microsoft.App/jobs'
                   and resource['properties']['configuration']['triggerType'] == 'Manual')
        app = next(resource for resource in self.broker['resources']
                   if resource['type'] == 'Microsoft.App/containerApps')
        self.assertEqual(job['identity']['userAssignedIdentities'], {
            "[format('{0}', parameters('schemaIdentity').id)]": {}
        })
        app_identities = PolicyExpression(app['identity']['userAssignedIdentities'], self.broker['variables'])
        self.assertEqual(app_identities.evaluate({
            'runtimeIdentity': {'id': 'synthetic-broker-runtime'},
            'graphObo': {'managedIdentityResourceId': 'synthetic-broker-obo'},
            'credentialOidcIdentity': {'id': 'synthetic-broker-oidc'},
        }), {'synthetic-broker-runtime': {}, 'synthetic-broker-obo': {}, 'synthetic-broker-oidc': {}})
        schema_environment = self.broker['variables']['schemaEnvironment']
        self.assertEqual(schema_environment['AZURE_CLIENT_ID'], "[parameters('schemaIdentity').clientId]")
        self.assertEqual(schema_environment['SQL_RUNTIME_CLIENT_ID'], "[parameters('runtimeIdentity').clientId]")
        self.assertEqual(schema_environment['SQL_RUNTIME_USER_NAME'], "[parameters('runtimeIdentity').name]")
        self.assertEqual(schema_environment['SQL_RECONCILE_CLIENT_ID'], "[parameters('reconcileIdentity').clientId]")
        self.assertEqual(schema_environment['SQL_RECONCILE_USER_NAME'], "[parameters('reconcileIdentity').name]")
        self.assertEqual(job['properties']['template']['containers'][0]['args'], ["[parameters('schemaAction')]"])

    def test_reconciliation_has_only_its_own_identity_and_ledger_configuration(self):
        job = next(resource for resource in self.broker['resources']
                   if resource['type'] == 'Microsoft.App/jobs'
                   and resource['properties']['configuration']['triggerType'] == 'Schedule')
        self.assertEqual(job['identity']['userAssignedIdentities'], {
            "[format('{0}', parameters('reconcileIdentity').id)]": {}
        })
        environment = {row['name']: row['value'] for row in self.broker['variables']['reconcileEnvironment']}
        self.assertEqual(environment['AZURE_CLIENT_ID'], "[parameters('reconcileIdentity').clientId]")
        self.assertEqual(set(environment), {
            'AZURE_SQL_SERVER', 'AZURE_SQL_DATABASE', 'AZURE_CLIENT_ID', 'AZURE_SUBSCRIPTION_ID',
            'AZURE_RESOURCE_GROUP', 'APIM_NAME', 'BROKER_PROFILES_JSON'})

    def test_portal_schema_job_uses_only_the_schema_identity_to_grant_runtime_sql_access(self):
        job = next(resource for resource in self.portal_schema['resources'].values()
                   if resource['type'] == 'Microsoft.App/jobs')
        self.assertEqual(job['identity']['userAssignedIdentities'], {
            "[format('{0}', parameters('schemaIdentity').id)]": {},
        })
        variables = self.portal_schema['variables']['variables']
        self.assertEqual(variables['PORTAL_SQL_AUTH'], 'managed-identity')
        self.assertEqual(variables['AZURE_CLIENT_ID'], "[parameters('schemaIdentity').clientId]")
        self.assertEqual(variables['PORTAL_SQL_RUNTIME_CLIENT_ID'], "[parameters('runtimeIdentity').clientId]")
        self.assertEqual(variables['PORTAL_SQL_DATABASE'], "[parameters('database')]")

    def test_app_entrypoints_pass_the_constructed_database_and_schema_identity(self):
        for template, expected_schema, expected_database in (
            (self.gateway, "[parameters('foundation').schemaIdentity]", "[parameters('foundation').databaseName]"),
            (self.portal, "[parameters('schemaIdentity')]", "[parameters('databaseName')]"),
        ):
            parameters = next(resource['properties']['parameters'] for resource in template['resources']
                              if {'database', 'schemaIdentity', 'runtimeIdentity'}
                              <= resource.get('properties', {}).get('parameters', {}).keys())
            self.assertEqual(parameters['schemaIdentity']['value'], expected_schema)
            self.assertEqual(parameters['database']['value'], expected_database)

    def test_each_app_exports_only_its_constructed_database_for_maintenance_inventory(self):
        for template in (self.gateway, self.portal):
            values = template['outputs']['managementMaintenance']['value']['sqlDatabaseIds']
            self.assertEqual(values, [template['outputs']['databaseId']['value']])


if __name__ == '__main__':
    unittest.main()
