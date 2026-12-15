"""Validate management inventories from the compiled infrastructure and app outputs."""
import copy
import unittest

from tests.support.bicep_helpers import compile_bicep
from tests.support.configuration_fixtures import public_parameters
from tests.support.management_fixtures import client_core_outputs
from tests.management.test_management_maintenance_rbac import MaintenanceExpression
from tests.network.test_nsg_deployment_order import dependency_graph
from tests.network.test_fixed_nsg_validation import fixture_config
from deployment.helpers import management_client_assets as assets
from deployment.helpers.log_privacy import foundry_audit_collectors


class ClientExpression(MaintenanceExpression):
    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[0] == 'call' and tree[1] == 'extensionResourceId':
            values = [self.evaluate(parameters, index, item, bindings) for item in tree[2]]
            return '/'.join(values)
        return super().evaluate(parameters, index, tree, bindings)


def resolve(template, value, parameters):
    return ClientExpression('[true()]', template.get('variables', {})).resolve(value, parameters)


class ManagementClientBicepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = compile_bicep('infra/main.bicep')
        cls.credential_network = compile_bicep('infra/modules/network/credential-broker-network.bicep')

    def test_aca_dev_firewall_and_environment_use_the_same_constructed_region(self):
        _, nodes = dependency_graph(self.core)
        def constructs(node, resource_type):
            resources = node.get('properties', {}).get('template', {}).get('resources', {})
            return any(resource['type'].casefold() == resource_type.casefold()
                       for resource in (resources.values() if isinstance(resources, dict) else resources))
        network, = [node for node in nodes.values()
                    if constructs(node, 'Microsoft.Network/virtualNetworks')]
        environments = [node for node in nodes.values()
                        if constructs(node, 'Microsoft.App/managedEnvironments')]
        self.assertTrue(any("-portal'" in node.get('name', '') for node in environments))
        network_region = network['properties']['parameters']['location']['value']
        self.assertEqual(network_region, "[variables('location')]")
        self.assertEqual(self.core['variables']['location'], "[parameters('configuration').location]")
        for module in environments:
            self.assertEqual(module['properties']['parameters']['location']['value'], network_region)
            resources = module['properties']['template']['resources']
            for resource in resources.values() if isinstance(resources, dict) else resources:
                if resource['type'].casefold() == 'microsoft.app/managedenvironments':
                    with self.subTest(environment=resource['name']):
                        self.assertEqual(resource['location'], "[parameters('location')]")

    def fixture(self):
        config = fixture_config()
        config['tenantId'] = public_parameters()['tenantId']
        config['foundryAuditCollectors'] = foundry_audit_collectors(config)
        outputs = client_core_outputs(config)
        expected = outputs['managementClientInventory']
        prefix = '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + config['resourceGroupNames']['svc']
        sql = prefix + '/providers/Microsoft.Sql/servers/sql-test-fixture/databases/sqldb-test-fixture-'
        expected['sqlDatabases'] = [{'alias': alias, 'id': sql + alias} for alias in ('credentials', 'portal')]
        platform = {'applicationId': expected['applications'][0], 'environmentId': expected['environments'][0]}
        broker_db, portal_db = expected['sqlDatabases']
        storage = outputs['auditStorage']
        added = [{'key': item['key'], 'value': storage[item['key']]} for item in config['foundryAuditCollectors']]
        base_storage = {key: value for key, value in storage.items() if key not in {item['key'] for item in added}}
        modules = {
            'management': ('management', {'managementVm': outputs['managementVm']}),
            'portal': ('portal', {'platform': platform}),
            'brokerEnvironment': ('broker-platform', {'platform': outputs['brokerPlatform']}),
            'monitoring': ('monitoring', {'monitoring': outputs['monitoring'], 'storage': base_storage,
                                         'additionalStorage': added}),
            'credentialSql': ('credential-sql', {'brokerDatabase': {'id': broker_db['id']},
                                                 'portalDatabase': {'id': portal_db['id']}}),
        }
        references = {}
        for symbol, (suffix, values) in modules.items():
            # The compiler can refer to the declaration symbol or the deployment name.
            reference = {'outputs': {key: {'value': value} for key, value in values.items()}}
            references[symbol] = reference
            references[config['resourceStem'] + '-' + suffix] = reference
        parameters = {'configuration': config, 'phase': 'core', '__references': references}
        state = {**{key: config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem')}, 'outputs': outputs}
        return config, parameters, expected, state

    def test_initial_core_inventory_uses_actual_outputs_including_both_empty_databases(self):
        _, parameters, expected, _ = self.fixture()
        actual = resolve(self.core, self.core['outputs']['managementClientInventory']['value'], parameters)
        self.assertEqual(actual, expected)
        parameters['phase'] = 'monitoring'
        self.assertEqual(resolve(self.core, self.core['outputs']['managementClientInventory']['value'], parameters), {})

    def test_app_deployments_extend_the_constructed_core_inventory(self):
        config, parameters, _, state = self.fixture()
        core = resolve(self.core, self.core['outputs']['managementClientInventory']['value'], parameters)
        combined = copy.deepcopy(core)
        for component in ('portal', 'gateway'):
            outputs = {'managementMaintenance': assets._expected_targets(config)[component]}
            combined, _ = assets._merge_outputs(config, combined, outputs, component)
        state['outputs']['managementClientInventory'] = combined
        self.assertEqual(assets.management_client_inventory(config, state), combined)
        self.assertEqual(len(combined['applications']), 2)
        self.assertEqual(len(combined['jobs']), 3)
        self.assertEqual(combined['sqlDatabases'], core['sqlDatabases'])
        self.assertEqual(combined['environments'], core['environments'])

    def test_broker_firewall_routes_https_to_the_approved_azure_endpoints(self):
        template = self.credential_network
        resource = template['resources']['rules']
        parameters = {'managementPrefix': '10.70.2.128/26',
                      'portalPrefix': '10.70.2.192/26', 'apimPrefix': '10.70.2.64/26',
                      'brokerPrefix': fixture_config()['network']['subnetPrefixes']['broker'],
                      'stem': 'test-fixture', 'privateEndpointNicIds': [], 'referencePrivateIps': ['10.70.1.10']}
        from tests.network.test_nsg_rule_priorities import FixedExpression
        rules = FixedExpression('[true()]', template).resolve(resource['properties']['ruleCollections'], parameters)
        self.assertEqual([collection['name'] for collection in rules], ['credential-broker-azure'])
        routes = rules[0]['rules']
        self.assertEqual({item['name']: (item['sourceAddresses'], item['targetFqdns']) for item in routes}, {
            'allow-aca-entra-login': ([parameters['portalPrefix'], parameters['brokerPrefix']],
                                     ['login.microsoftonline.com']),
            'allow-broker-arm': ([parameters['brokerPrefix']], ['management.azure.com']),
        })
        for item in routes:
            self.assertEqual(item['ruleType'], 'ApplicationRule')
            self.assertEqual(item['protocols'], [{'protocolType': 'Https', 'port': 443}])
        self.assertNotIn('condition', resource)


if __name__ == '__main__': unittest.main()
