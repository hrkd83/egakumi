"""Compile management-client assets and validate the infrastructure and app inventories."""
import base64
import copy
import re
import unittest

from tests.support.bicep_helpers import compile_bicep
from tests.support.configuration_fixtures import public_parameters
from tests.support.management_fixtures import client_core_outputs
from tests.management.test_management_maintenance_rbac import MaintenanceExpression
from tests.network.test_nsg_deployment_order import ancestors, dependency_graph, same_template
from tests.network.test_fixed_nsg_validation import fixture_config
from deployment.helpers import management_client_assets as assets
from tests import REPOSITORY


ROOT = REPOSITORY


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
        cls.client = compile_bicep('infra/modules/management/management-maintenance-client.bicep')
        cls.core = compile_bicep('infra/main.bicep')
        cls.network = compile_bicep('infra/modules/network/network.bicep')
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
            environment, = [node for node in (resources.values() if isinstance(resources, dict) else resources)
                            if node['type'].casefold() == 'microsoft.app/managedenvironments']
            self.assertEqual(environment['location'], "[parameters('location')]")

    def fixture(self):
        config = fixture_config()
        config['tenantId'] = public_parameters()['tenantId']
        outputs = client_core_outputs(config)
        expected = outputs['managementClientInventory']
        prefix = '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + config['resourceGroupNames']['svc']
        sql = prefix + '/providers/Microsoft.Sql/servers/sql-test-fixture/databases/sqldb-test-fixture-'
        expected['sqlDatabases'] = [{'alias': alias, 'id': sql + alias} for alias in ('credentials', 'portal')]
        platform = {'applicationId': expected['applications'][0], 'environmentId': expected['environments'][0]}
        broker_db, portal_db = expected['sqlDatabases']
        modules = {
            'management': ('management', {'managementVm': outputs['managementVm']}),
            'portal': ('portal', {'platform': platform}),
            'brokerEnvironment': ('broker-platform', {'platform': outputs['brokerPlatform']}),
            'monitoring': ('monitoring', {'monitoring': outputs['monitoring'], 'storage': outputs['auditStorage']}),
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

    def test_client_embeds_current_public_source_and_exact_constructed_inventory(self):
        _, _, inventory, _ = self.fixture()
        self.assertEqual(self.client['parameters']['inventory']['type'], 'secureObject')
        resource, = self.client['resources']
        self.assertEqual(resource['type'], 'Microsoft.Compute/virtualMachines/runCommands')
        properties = resolve(self.client, resource['properties'],
                             {'vmName': 'vm-fixture-mgmt', 'location': 'japaneast', 'tags': {}, 'inventory': inventory})
        script = properties['source']['script']
        embedded = dict(re.findall(r"export (CORE_MAINTENANCE_[A-Z_]+_B64)='([^']*)'", script))
        self.assertEqual(base64.b64decode(embedded['CORE_MAINTENANCE_SOURCE_B64']).decode(),
                         (ROOT / 'scripts/operations/management_client.py').read_text(encoding='utf-8'))
        self.assertEqual(base64.b64decode(embedded['CORE_MAINTENANCE_REQUIREMENTS_B64']).decode().replace('\r\n', '\n'),
                         (ROOT / 'scripts/operations/maintenance-requirements.txt').read_text(encoding='utf-8'))
        import json
        self.assertEqual(json.loads(base64.b64decode(embedded['CORE_MAINTENANCE_INVENTORY_B64'])), inventory)
        self.assertFalse(properties['asyncExecution'])
        self.assertTrue(properties['treatFailureAsDeploymentFailure'])
        self.assertEqual(properties['timeoutInSeconds'], 1800)

    def test_initial_core_inventory_uses_actual_outputs_including_both_empty_databases(self):
        _, parameters, expected, _ = self.fixture()
        actual = resolve(self.core, self.core['outputs']['managementClientInventory']['value'], parameters)
        self.assertEqual(actual, expected)
        parameters['phase'] = 'monitoring'
        self.assertEqual(resolve(self.core, self.core['outputs']['managementClientInventory']['value'], parameters), {})

    def test_core_client_waits_for_network_dns_and_guest_bootstrap(self):
        graph, nodes = dependency_graph(self.core)
        selected = [key for key, node in nodes.items()
                    if same_template(node.get('properties', {}).get('template'), self.client)]
        self.assertEqual(len(selected), 1)
        predecessors = ancestors(graph, selected[0])
        required = ('credential-network', 'credential-sql', 'audit-private-dns-link')
        names = [node['name'] for key, node in nodes.items() if key in predecessors]
        for suffix in required:
            with self.subTest(suffix=suffix): self.assertTrue(any(suffix in name for name in names))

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

    def test_broker_firewall_has_only_routed_azure_and_package_traffic(self):
        template = self.credential_network
        resource = template['resources']['rules']
        parameters = {'managementPrefix': '10.70.2.128/26',
                      'portalPrefix': '10.70.2.192/26', 'apimPrefix': '10.70.2.64/26',
                      'brokerPrefix': fixture_config()['network']['subnetPrefixes']['broker'],
                      'stem': 'test-fixture', 'privateEndpointNicIds': [], 'referencePrivateIps': ['10.70.1.10']}
        from tests.network.test_nsg_rule_priorities import FixedExpression
        rules = FixedExpression('[true()]', template).resolve(resource['properties']['ruleCollections'], parameters)
        self.assertEqual([collection['name'] for collection in rules], ['credential-broker-azure'])
        self.assertEqual({rule['ruleType'] for collection in rules for rule in collection['rules']}, {'ApplicationRule'})
        build = next(rule for collection in rules for rule in collection['rules'] if rule['name'] == 'allow-mgmt-vm-python-build')
        self.assertEqual(build['sourceAddresses'], [parameters['managementPrefix']])
        self.assertTrue({'pypi.org', 'files.pythonhosted.org'} <= set(build['targetFqdns']))
        self.assertEqual(build['protocols'], [{'protocolType': 'Https', 'port': 443}])
        self.assertNotIn('condition', resource)
        self.assertTrue({'azure.archive.ubuntu.com', 'archive.ubuntu.com', 'security.ubuntu.com'}
                        <= set(self.network['variables']['linuxPackageFqdns']))


if __name__ == '__main__': unittest.main()
