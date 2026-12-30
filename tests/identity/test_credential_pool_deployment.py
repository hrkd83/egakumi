"""SQLプールの命名、設定移行と配備の停止条件を確認する。"""
from tests.support.bicep_helpers import compile_bicep, template_resources

import copy
import json
import sys
import unittest
from unittest import mock
from uuid import UUID
from tests import REPOSITORY

ROOT = REPOSITORY
sys.path.insert(0, str(ROOT / 'apps/credential-broker/deploy'))
from deployment.helpers.credential_pools import (
    broker_session_settings, logical_profiles, physical_providers, resource_names, verify_existing_provider_registrations,
)
from deployment.helpers.apim_naming import apim_instance_id, apim_name
from deployment.helpers.credential_provider_federation import FIC_GRANT, PROVIDER_API, provider_properties
from deployment.helpers.configuration import normalize_configuration, build_bicep_configuration, ConfigurationError, _compose_configuration_source
from broker_deployment import wait_for_schema
from deployment.deploy_gateway import foundation_inputs
from tests.support.configuration_fixtures import fixture, public_parameters
from tests.support.arm_helpers import ArmExpression
from tests.support.management_fixtures import client_core_outputs
from tests.network.test_parameter_ip_ownership import NetworkArmExpression


def raw_fixture(profile='prod'):
    value = fixture()
    master = _compose_configuration_source(ROOT / 'params' / f'{profile}.example.json', public_parameters(profile))
    value['credentialProviders'] = master['credentialProviders']
    value['gateway']['authentication']['credentialLogin'] = master['gateway']['authentication']['credentialLogin']
    value['credentialProviders'][0]['clientId'] = '44444444-4444-4444-8444-444444444444'
    value['credentialProviders'][0]['oauthTenantId'] = value['tenantId']
    return value


def configured():
    return normalize_configuration(raw_fixture())


class CredentialPoolDeploymentTests(unittest.TestCase):
    def test_pool_expansion_is_stable_and_does_not_mutate_input(self):
        config = configured()
        original = copy.deepcopy(config)
        providers = physical_providers(config)
        self.assertEqual([p['name'] for p in providers], ['graph-delegated-' + c for c in 'abcdefghijkl'])
        config['credentialProviders'][0]['pool']['count'] = 13
        self.assertEqual(physical_providers(config)[:12], providers)
        self.assertEqual(original['credentialProviders'][0]['name'], 'graph-delegated')

    def test_public_broker_profiles_use_the_selected_oidc_client_and_pools(self):
        expected_pools = [{'name': 'graph-delegated-' + suffix, 'capacity': 8000}
                          for suffix in 'abcdefghijkl']
        for name in ('prod', 'stg', 'dev'):
            with self.subTest(profile=name):
                config = normalize_configuration(raw_fixture(name))
                public = build_bicep_configuration(config)
                profile = logical_profiles(config)['graph-delegated']
                self.assertEqual(profile['clientId'], config['gateway']['authentication']['credentialLogin']['identity']['clientId'])
                self.assertEqual(profile['pools'], expected_pools)

    def test_provider_preflight_requires_every_prepared_federation(self):
        config = configured()
        config['credentialProviders'][0]['pool']['count'] = 2
        apim = '/subscriptions/synthetic/resourceGroups/rg-fixture/providers/Microsoft.ApiManagement/service/apim-fixture'
        first = apim + '/authorizationProviders/graph-delegated-a'
        second = apim + '/authorizationProviders/graph-delegated-b'
        def existing(resource_id, provider):
            properties = provider_properties(provider, 'apim-fixture')
            properties['oauth2']['federatedIdentityCredentialsProperties'] = {
                'issuer': f"https://login.microsoftonline.com/{config['tenantId']}/v2.0",
                'subject': f"synthetic-subject-{provider['name']}",
                'audience': 'api://AzureADTokenExchange',
            }
            return {'statusCode': 200, 'body': {'id': resource_id.upper(), 'properties': properties}}
        transport = mock.Mock()
        responses = [existing(resource_id, provider)
                     for resource_id, provider in zip((first, second), physical_providers(config))]
        transport.request.side_effect = responses
        verify_existing_provider_registrations(config, apim, transport)
        self.assertEqual(transport.request.call_args_list, [
            mock.call('GET', path + '?api-version=' + PROVIDER_API) for path in (first, second)
        ])

        responses[0]['body']['properties']['oauth2']['grantTypes'][FIC_GRANT]['clientId'] = 'SYNTHETIC-CHANGED'
        for response in (responses[0], {'statusCode': 403}, {'statusCode': 404}):
            error = 'provider federation differs'
            with self.subTest(error=error):
                transport.reset_mock()
                transport.request.side_effect = [response]
                with self.assertRaisesRegex(ValueError, error) as raised:
                    verify_existing_provider_registrations(config, apim, transport)
                transport.request.assert_called_once_with('GET', first + '?api-version=' + PROVIDER_API)
                self.assertNotIn('SYNTHETIC-CHANGED', str(raised.exception))

    def test_empty_business_login_keeps_internal_broker_defaults_without_inventing_authentication(self):
        raw = raw_fixture()
        raw['gateway']['authentication'].pop('credentialLogin')
        raw['credentialProviders'] = []
        before = copy.deepcopy(raw)
        config = normalize_configuration(raw)
        public = build_bicep_configuration(config)
        self.assertEqual(raw, before)
        self.assertNotIn('credentialLogin', public['gateway']['authentication'])
        self.assertEqual(public['credentialProfiles'], {})
        self.assertEqual(public['credentialPhysicalProviders'], [])
        self.assertEqual(public['credentialBrokerSession'], broker_session_settings(config))
        self.assertGreater(public['credentialBroker']['minReplicas'], 0)

    def test_compiled_broker_resource_graph_is_always_present_and_keeps_sql_phase_gate(self):
        gateway = compile_bicep('apps/api-gateway/deploy/main.bicep')
        for suffix in ('access', 'broker'):
            with self.subTest(module=suffix):
                module, = [item for item in gateway['resources']
                           if '-gateway-' + suffix + "'" in item['name']]
                self.assertNotIn('condition', module)
        settings, = [item for item in gateway['resources']
                     if 'credentialBrokerUrl' in item.get('properties', {}).get('parameters', {})]
        self.assertEqual(settings['condition'], '[parameters(\'deployApplication\')]')
        broker = compile_bicep('apps/credential-broker/deploy/broker.bicep')
        broker_module, = [item for item in template_resources(gateway) if "-gateway-broker'" in item['name']]
        self.assertEqual(gateway['parameters']['brokerCpu']['type'], 'string')
        self.assertEqual(broker_module['properties']['parameters']['cpu']['value'], "[parameters('brokerCpu')]")
        self.assertEqual(gateway['parameters']['responsesCatalog']['type'], 'string')
        self.assertEqual(broker_module['properties']['parameters']['responsesCatalog']['value'],
                         "[parameters('responsesCatalog')]")
        self.assertIn("'FOUNDRY_RESPONSES_CATALOG', parameters('responsesCatalog')",
                      broker['variables']['runtimeEnvironment'])
        self.assertIs(gateway['parameters']['responsesWebSocketEnabled']['defaultValue'], False)
        self.assertIs(broker['parameters']['responsesWebSocketEnabled']['defaultValue'], False)
        self.assertEqual(broker_module['properties']['parameters']['responsesWebSocketEnabled']['value'],
                         "[parameters('responsesWebSocketEnabled')]")
        self.assertIn("if(parameters('responsesWebSocketEnabled'), createObject('RESPONSES_WEBSOCKET_ENABLED', 'true')",
                      broker['variables']['runtimeEnvironment'])
        app, = [item for item in broker['resources'] if item['type'].lower() == 'microsoft.app/containerapps']
        self.assertIn("variables('runtimeEnvironment')", app['properties']['template']['containers'][0]['env'])
        self.assertEqual(app['properties']['template']['containers'][0]['resources']['cpu'], "[json(parameters('cpu'))]")
        self.assertEqual(app['condition'], '[parameters(\'deployApplication\')]')
        migration, = [item for item in broker['resources'] if item['type'].lower() == 'microsoft.app/jobs'
                      and item['properties']['configuration']['triggerType'] == 'Manual']
        self.assertNotIn('condition', migration)
        reconciliation, = [item for item in broker['resources'] if item['type'].lower() == 'microsoft.app/jobs'
                           and item['properties']['configuration']['triggerType'] == 'Schedule']
        self.assertEqual(reconciliation['condition'], '[parameters(\'deployApplication\')]')
        apim = compile_bicep('apps/api-gateway/deploy/apim-settings.bicep')
        for resource in apim['resources']:
            if 'credential-broker' in resource['name']:
                self.assertNotIn('condition', resource)
        for parameter in ('credentialBrokerUrl', 'credentialBrokerSecretIdentifier'):
            self.assertNotIn('defaultValue', apim['parameters'][parameter])

    def test_gateway_access_declares_one_secret_and_keeps_rbac_for_existing_keys(self):
        gateway = compile_bicep('apps/api-gateway/deploy/main.bicep')
        access, = [item for item in template_resources(gateway) if '-gateway-access' in item['name']]
        resources = list(template_resources(access['properties']['template']))
        secret, = [item for item in resources if item['type'] == 'Microsoft.KeyVault/vaults/secrets']
        self.assertIn('core-credential-broker-key', secret['name'])
        self.assertEqual(secret['condition'], "[not(empty(parameters('brokerKey')))]")
        role, = [item for item in resources if item['type'] == 'Microsoft.Authorization/roleAssignments'
                 and 'core-credential-broker-key' in item.get('scope', '')]
        self.assertEqual(role['scope'],
                         "[resourceId('Microsoft.KeyVault/vaults/secrets', parameters('apimVaultName'), 'core-credential-broker-key')]")
        self.assertEqual(role['dependsOn'], ['key'])
        self.assertNotIn('condition', role)

    def test_pool_limit_and_physical_name_collision_are_rejected(self):
        raw = raw_fixture()
        raw['credentialProviders'][0]['pool']['capacity'] = 10001
        with self.assertRaises(ConfigurationError): normalize_configuration(raw)
        raw = raw_fixture()
        duplicate = copy.deepcopy(raw['credentialProviders'][0])
        duplicate.pop('pool'); duplicate['name']='graph-delegated-a'; duplicate['connectionNames']=['fixed']
        raw['credentialProviders'].append(duplicate)
        with self.assertRaises(ConfigurationError): normalize_configuration(raw)

    def test_failed_schema_job_stops_before_any_application_deployment(self):
        config = configured()
        class Failed:
            def request(self, *args):
                return {'statusCode': 200, 'body': {'name':'execution', 'properties':{'status':'Failed'}}}
        with self.assertRaisesRegex(ValueError, 'not updated'):
            wait_for_schema(config, 'execution', Failed(), sleep=lambda _: None)

    def test_foreign_foundation_state_is_rejected(self):
        config = configured()
        with self.assertRaisesRegex(ValueError, 'differs'):
            foundation_inputs(config, {})

    def test_sql_deployment_outputs_reach_runtime_with_variable_environment_names(self):
        for stem in ('dev-egakumi', 'staging-orion'):
            with self.subTest(stem=stem):
                config = configured()
                config['resourceStem'] = stem
                config['resourceGroupNames'] = {layer: 'rg-' + stem + '-' + layer
                                                for layer in config['resourceGroupNames']}
                names = resource_names(config)
                groups = config['resourceGroupNames']
                group_base = '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/'
                id_base = group_base + groups['id'] + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/'
                broker_environment = 'cae-' + stem + '-broker'
                broker_base = group_base + groups['svc'] + '/providers/Microsoft.App/managedEnvironments/'
                subnet_base = group_base + groups['nw'] + '/providers/Microsoft.Network/virtualNetworks/'
                sql_server_id = group_base + groups['svc'] + '/providers/Microsoft.Sql/servers/' + names['sqlServer']
                roles = '/subscriptions/' + config['subscriptionId'] + '/providers/Microsoft.Authorization/roleDefinitions/'
                identities = {}
                for index, (field, purpose) in enumerate((('runtimeIdentity', 'credential-broker'),
                        ('schemaIdentity', 'credential-schema'), ('reconcileIdentity', 'credential-reconcile')), 20):
                    name = f'id-{stem}-{purpose}'
                    identities[field] = {'id': id_base + name, 'name': name,
                        'clientId': str(UUID(int=index, version=4)), 'principalId': str(UUID(int=index + 10, version=4))}
                cosmos, language = f'cosno-{stem}-pii', f'aif-{stem}-language'
                foundation = {
                    'resourceGroup': config['resourceGroupNames']['svc'],
                    'piiMasking': {'cosmosEndpoint': f'https://{cosmos}.documents.azure.com',
                                   'languageEndpoint': f'https://{language}.cognitiveservices.azure.com',
                                   'database': f'cosmos-{stem}-masking', 'container': 'receipts'},
                    'identityResourceGroup': config['resourceGroupNames']['id'],
                    'apimName': apim_name(config),
                    'vaultName': f'kv-{stem}-app',
                    'apimVaultName': 'kv-' + stem + '-api',
                    'sqlServer': 'sql-' + stem + '.database.windows.net',
                    'sqlServerId': sql_server_id, 'databaseName': names['database'],
                    'databaseId': sql_server_id + '/databases/' + names['database'],
                    'credentialManagerRoleIds': {'broker': roles + str(UUID(int=40, version=4)),
                                                 'reconcile': roles + str(UUID(int=41, version=4))},
                    **identities,
                    'environmentName': 'cae-' + stem,
                    'environmentDomain': 'environment.example.com',
                    'brokerEnvironmentName': broker_environment,
                    'brokerEnvironmentId': broker_base + broker_environment,
                    'brokerEnvironmentDomain': 'synthetic-broker.fixture.' + 'azurecontainerapps.io',
                    'brokerSubnetId': subnet_base + 'vnet-' + stem + '/subnets/CredentialBrokerSubnet',
                    'registryName': 'cr' + stem.replace('-', '') + 'app',
                }
                state = {key: config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem')}
                state['apimInstanceId'] = apim_instance_id(config)
                host = config['gateway']['publicHostName']
                state['outputs'] = {'gatewayFoundation': foundation,
                    **client_core_outputs(config),
                    'ingressSecrets': {'enabled': True, 'l7IngressEnabled': True, 'publicHostName': host}}
                original = copy.deepcopy(state)
                inputs = foundation_inputs(config, state)
                self.assertEqual(names['sqlServer'], 'sql-' + stem)
                self.assertEqual(names['database'], 'sqldb-' + stem + '-credentials')
                self.assertEqual(inputs['sqlServer'], foundation['sqlServer'])
                self.assertEqual(inputs['schemaIdentity']['id'], id_base + names['schemaIdentity'])
                self.assertEqual(inputs['brokerEnvironmentId'], broker_base + broker_environment)
                self.assertEqual(inputs['brokerEnvironmentDomain'], foundation['brokerEnvironmentDomain'])
                self.assertEqual(inputs['databaseName'], names['database'])
                self.assertEqual(inputs['runtimeIdentity'], identities['runtimeIdentity'])
                self.assertEqual(state, original)

    def test_sql_is_private_and_separate_from_runtime_admin(self):
        sql = (ROOT/'infra/modules/services/shared-sql.bicep').read_text(encoding='utf-8')
        self.assertIn("publicNetworkAccess: 'Disabled'", sql)
        self.assertIn('azureADOnlyAuthentication: true', sql)
        self.assertIn("principalType: 'Group'", sql)
        self.assertIn('sid: administration.entraDbaGroupId', sql)
        self.assertIn('retentionDays: database.settings.backupRetentionDays', sql)
        app = (ROOT/'apps/credential-broker/deploy/broker.bicep').read_text(encoding='utf-8')
        self.assertIn('SQL_RUNTIME_CLIENT_ID: runtimeIdentity.clientId', app)
        self.assertIn('AZURE_CLIENT_ID: schemaIdentity.clientId', app)
        self.assertIn('if (deployApplication)', app)
        self.assertIn('BROKER_LOGIN_CALLS_PER_MINUTE: string(loginCallsPerMinute)',app)

    def test_compiled_job_names_match_runtime_and_fit_the_supported_stem_limit(self):
        template = compile_bicep('apps/credential-broker/deploy/broker.bicep')
        jobs = [item for item in template['resources'] if item['type'].lower() == 'microsoft.app/jobs']
        self.assertEqual(len(jobs), 2)
        scheduled = [item for item in jobs if item['properties']['configuration']['triggerType'] == 'Schedule']
        self.assertEqual(len(scheduled), 1)
        schedule = scheduled[0]['properties']['configuration']['scheduleTriggerConfig']
        self.assertEqual(schedule, {'cronExpression': '17 * * * *', 'replicaCompletionCount': 1, 'parallelism': 1})
        container, = scheduled[0]['properties']['template']['containers']
        self.assertEqual(container['command'], ['python', '-m', 'credential_broker.cli'])
        self.assertEqual(container['args'], ['reconcile', '--execute'])
        for stem in ('dev-egakumi', 'staging-orion', 'stage-' + 'p' * 11):
            config = configured()
            config['resourceStem'] = stem
            names = resource_names(config)
            actual = [ArmExpression(item['name']).evaluate({'stem': stem}, 0) for item in jobs]
            self.assertEqual(set(actual), {names['schemaJob'], names['reconcileJob']})
            for name in actual:
                self.assertLessEqual(len(name), 32)
                self.assertRegex(name, r'^[a-z][a-z0-9-]*[a-z0-9]$')
                self.assertNotIn('--', name)

    def test_broker_probes_require_verified_user_ledger_capability(self):
        template = compile_bicep('apps/credential-broker/deploy/broker.bicep')
        app, = [item for item in template['resources']
                if item['type'].lower() == 'microsoft.app/containerapps']
        container, = app['properties']['template']['containers']
        probe, = [item for item in container['copy']
                  if item['name'] == 'probes']
        http = probe['input']['httpGet']
        self.assertEqual((http['port'], http['scheme']), (8000, 'HTTP'))
        self.assertEqual(http['path'], "[if(equals(createArray('Startup', 'Readiness', 'Liveness')[copyIndex('probes')], "
                         "'Startup'), '/health/pii-masking-v2', '/health/gateway-caller-v1')]")

    def test_broker_application_and_apim_url_match_with_the_longest_supported_stem(self):
        """有効な最大長入力を短縮せず、ACA作成・出力・参照先・Pythonの名前を照合する。"""
        broker = compile_bicep('apps/credential-broker/deploy/broker.bicep')
        gateway = compile_bicep('apps/api-gateway/deploy/main.bicep')
        app, = [item for item in broker['resources'] if item['type'].lower() == 'microsoft.app/containerapps']
        deployment, = [item for item in gateway['resources'] if "-gateway-broker'" in item['name']]
        settings, = [item for item in gateway['resources']
                     if 'credentialBrokerUrl' in item.get('properties', {}).get('parameters', {})]
        for product, environment in (('sample', 'dev'), ('p' * 12, 'test')):
            with self.subTest(product=product, environment=environment):
                raw = raw_fixture()
                raw['productName'], raw['environmentName'] = product, environment
                config = normalize_configuration(raw)
                stem = config['resourceStem']
                expected = 'ca-' + stem + '-credentials'
                parameters = {'stem': stem}
                self.assertEqual(ArmExpression(app['name']).evaluate(parameters, 0), expected)
                self.assertEqual(ArmExpression(broker['outputs']['applicationName']['value']).evaluate(parameters, 0), expected)
                self.assertEqual(resource_names(config)['application'], expected)
                self.assertLessEqual(len(expected), 32)
                self.assertRegex(expected, r'^[a-z][a-z0-9-]*[a-z0-9]$')
                self.assertNotIn('--', expected)
                domain = 'broker-environment.example.invalid'
                environment_id = '/mock/Microsoft.App/managedEnvironments/cae-' + stem + '-broker'
                parameters['__references'] = {environment_id: {'defaultDomain': domain}}
                broker_expression = NetworkArmExpression('[true()]', broker)
                outputs = {key: {'value': broker_expression.resolve(broker['outputs'][key]['value'], parameters)}
                           for key in ('applicationName', 'environmentDomain', 'environmentId')}
                self.assertEqual(outputs['environmentId']['value'], environment_id)
                self.assertEqual(broker_expression.resolve(app['properties']['managedEnvironmentId'], parameters),
                                 environment_id)
                gateway_expression = NetworkArmExpression('[true()]', gateway)
                gateway_parameters = {'configuration': {'resourceStem': stem}}
                deployment_name = gateway_expression.resolve(deployment['name'], gateway_parameters)
                deployment_id = '/mock/Microsoft.Resources/deployments/' + deployment_name
                gateway_parameters['__references'] = {deployment_id: {'outputs': outputs}}
                url_expression = settings['properties']['parameters']['credentialBrokerUrl']['value']
                url = gateway_expression.resolve(url_expression, gateway_parameters)
                self.assertEqual(url, 'https://' + expected + '.' + domain)
                self.assertEqual(gateway_expression.resolve(gateway['outputs']['credentialBroker']['value']['url'],
                                                            gateway_parameters), url)
                if product == 'p' * 12:
                    self.assertEqual(len(stem), 17)
                    self.assertEqual(len(expected), 32)


if __name__ == '__main__': unittest.main()
