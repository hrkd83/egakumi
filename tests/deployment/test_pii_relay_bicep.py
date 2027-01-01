"""PII 中継のコンパイル済み ARM 式を合成データで検証する。Azure には接続しない。"""
import unittest
from unittest.mock import Mock
from uuid import UUID

from deployment.helpers.cleanup import _arm_guid
from deployment.helpers.key_vault_naming import apim_vault_name, application_vault_origin
from deployment.helpers.pii_foundation import receipt_account_name
from deployment.helpers.pii_platform import verify_pii_platform
from deployment.helpers.subnet_names import subnet_resource_id
from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


CONFIG = {
    'tenantId': str(UUID(int=1)),
    'subscriptionId': '<AZURE_SUBSCRIPTION_ID>', 'location': 'fixture',
    'environmentName': 'sample', 'productName': 'test', 'resourceStem': 'sample-test',
    'resourceGroupNames': {key: f'rg-sample-test-{key}' for key in ('id', 'svc', 'nw')},
    'network': {'subnetPrefixes': {'pii': '192.0.2.0/26', 'apim': '192.0.2.64/26'}},
}
SUB = '/subscriptions/' + CONFIG['subscriptionId']
SVC = SUB + '/resourceGroups/rg-sample-test-svc/providers/'
IDS = SUB + '/resourceGroups/rg-sample-test-id/providers/'
RUNTIME = IDS + 'Microsoft.ManagedIdentity/userAssignedIdentities/id-sample-test-pii'
RUNTIME_PRINCIPAL = str(UUID(int=2))
RUNTIME_CLIENT = str(UUID(int=3))
PULL_PRINCIPAL = '<PULL_PRINCIPAL_ID>'
DOMAIN = 'synthetic.fixture.' + 'azurecontainerapps.io'
COSMOS = f"https://{receipt_account_name(CONFIG['resourceStem'])}.documents.azure.com:443/"
PLATFORM = {
    'environmentName': 'cae-sample-test-pii', 'appName': 'ca-sample-test-pii',
    'environmentId': SVC + 'Microsoft.App/managedEnvironments/cae-sample-test-pii',
    'defaultDomain': DOMAIN, 'backendHost': 'ca-sample-test-pii.' + DOMAIN,
    'infrastructureSubnetId': subnet_resource_id(CONFIG, 'pii'), 'privateIp': '192.0.2.8',
}
DIGEST = 'sha256:' + 'a' * 64


def group(module):
    return {'name': CONFIG['resourceGroupNames'][module], 'location': CONFIG['location'],
            'tags': {'azd-env-name': 'sample', 'azd-product': 'test', 'module': module}}


class RelayExpression(PolicyExpression):
    """共通の ARM 読取器に、入れ子の RG と割当 ID の解決を追加する。"""

    def resolve(self, value, parameters, index=0):
        if isinstance(value, dict):
            return {self.resolve(key, parameters, index): self.resolve(item, parameters, index)
                    for key, item in value.items()}
        return super().resolve(value, parameters, index)

    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[0] == 'call' and tree[1] in {
            'resourceGroup', 'subscription', 'resourceId', 'extensionResourceId', 'subscriptionResourceId',
            'range', 'guid', 'mul', 'toLower', 'less', 'fail',
        }:
            _, name, args = tree
            values = [self.evaluate(parameters, index, arg, bindings) for arg in args]
            if name == 'resourceGroup':
                return parameters['__group']
            if name == 'subscription':
                return {'subscriptionId': CONFIG['subscriptionId']}
            if name == 'resourceId':
                rg = parameters['__group']['name'] if '/' in values[0] else values.pop(0)
                namespace, *types = values[0].split('/')
                parts = '/'.join(f'{kind}/{part}' for kind, part in zip(types, values[1:], strict=True))
                return f'{SUB}/resourceGroups/{rg}/providers/{namespace}/{parts}'
            if name == 'extensionResourceId':
                return values[0] + '/providers/' + '/'.join(values[1:])
            if name == 'subscriptionResourceId':
                return SUB + '/providers/' + '/'.join(values)
            if name == 'range':
                return list(range(values[0], sum(values)))
            if name == 'guid':
                return _arm_guid(*values)
            if name == 'mul':
                return values[0] * values[1]
            if name == 'toLower':
                return values[0].lower()
            if name == 'less':
                return values[0] < values[1]
            raise ValueError(values[0])
        return super().evaluate(parameters, index, tree, bindings)


def resolve(template, value, params):
    return RelayExpression('[true()]', template.get('variables', {}),
                           functions=template.get('functions', [])).resolve(value, params)


class PiiRelayBicepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = compile_bicep('apps/pii-relay/deploy/main.bicep')
        cls.receipts = compile_bicep('infra/modules/services/pii-receipts.bicep')
        resources = list(template_resources(cls.main))
        cls.app, = [item for item in resources if item['type'] == 'Microsoft.App/containerApps']
        cls.modules = {resolve(cls.main, item['name'], {'stem': CONFIG['resourceStem']}): item
                       for item in resources if item['type'] == 'Microsoft.Resources/deployments'}

    def deploy(self, *, identity_group=None, service_group=None, **changes):
        refs = {
            RUNTIME: {'principalId': RUNTIME_PRINCIPAL, 'clientId': RUNTIME_CLIENT},
            RUNTIME + '-pull': {'principalId': PULL_PRINCIPAL},
            'registry': {'loginServer': 'registry.invalid'},
            'account': {'documentEndpoint': COSMOS},
            'apimVault': {'vaultUri': f"https://{apim_vault_name(CONFIG['resourceStem'])}.vault.azure.net/"},
            'appVault': {'vaultUri': application_vault_origin(CONFIG['resourceStem']) + '/'},
        }
        params = {key: item['defaultValue'] for key, item in self.main['parameters'].items()
                  if 'defaultValue' in item}
        params.update(stem=CONFIG['resourceStem'], platform=PLATFORM, imageDigest=DIGEST,
                      apimPrefix=CONFIG['network']['subnetPrefixes']['apim'],
                      __references=refs, __group=service_group or group('svc'))
        params.update(changes)
        resources = {}
        for task, prefix, rg in [('identity', IDS, identity_group or group('id')), ('access', SVC, group('svc'))]:
            name = 'sample-test-pii-' + task
            module = self.modules[name]
            props = module['properties']
            self.assertEqual(props['mode'], 'Incremental')
            self.assertEqual(resolve(self.main, module.get('resourceGroup', group('svc')['name']), params), rg['name'])
            self.assertTrue(set(resolve(self.main, module.get('dependsOn', []), params)) <= refs.keys())
            arguments = {key: resolve(self.main, item['value'], params) for key, item in props['parameters'].items()}
            arguments.update(__group=rg, __references=refs)
            template = props['template']
            resources[task] = [resolve(template, item, arguments) for item in template_resources(template)
                               if not item.get('existing') and resolve(template, item.get('condition', True), arguments)]
            refs[prefix + 'Microsoft.Resources/deployments/' + name] = {
                'outputs': resolve(template, template['outputs'], arguments)}
        return resolve(self.main, self.app, params), resources

    def test_ingress_and_key_references_pass_cutover_checks(self):
        app, resources = self.deploy()
        self.assertEqual([item['name'] for item in resources['identity']],
                         ['id-sample-test-pii', 'id-sample-test-pii-pull'])
        for item in resources['identity']:
            self.assertEqual(item['type'], 'Microsoft.ManagedIdentity/userAssignedIdentities')
            self.assertEqual(item['tags'], group('id')['tags'])
        self.assertIn(SVC + 'Microsoft.Resources/deployments/sample-test-pii-access', app['dependsOn'])
        props = app['properties']
        settings = props['configuration']
        self.assertEqual(settings['identitySettings'], [{'identity': RUNTIME, 'lifecycle': 'Main'},
                                                       {'identity': RUNTIME + '-pull', 'lifecycle': 'None'}])
        self.assertEqual(settings['registries'], [{'server': 'registry.invalid', 'identity': RUNTIME + '-pull'}])
        self.assertTrue(all(set(item) == {'identity', 'name', 'keyVaultUrl'} for item in settings['secrets']))
        # Azure が返す稼働状態と FQDN、ID の読取結果を補い、配備手順と同じ検査へ渡す。
        settings['ingress']['fqdn'] = PLATFORM['backendHost']
        props.update(provisioningState='Succeeded', runningStatus='Running',
                     latestRevisionName='revision', latestReadyRevisionName='revision')
        app['id'] = SVC + app['type'] + '/' + app['name']
        environment = {
            'name': PLATFORM['environmentName'], 'id': PLATFORM['environmentId'],
            'type': 'Microsoft.App/managedEnvironments', 'tags': group('svc')['tags'], 'location': CONFIG['location'],
            'properties': {'provisioningState': 'Succeeded', 'publicNetworkAccess': 'Disabled',
                           'staticIp': PLATFORM['privateIp'], 'defaultDomain': DOMAIN,
                           'vnetConfiguration': {'internal': True, 'infrastructureSubnetId': PLATFORM['infrastructureSubnetId']}},
        }
        zone = SUB + '/resourceGroups/rg-sample-test-nw/providers/Microsoft.Network/privateDnsZones/' + DOMAIN
        link = {'id': zone + '/virtualNetworkLinks/link-sample-test-pii',
                'properties': {'registrationEnabled': False, 'provisioningState': 'Succeeded',
                               'virtualNetworkLinkState': 'Completed',
                               'virtualNetwork': {'id': PLATFORM['infrastructureSubnetId'].rsplit('/subnets/', 1)[0]}}}
        record = {'id': zone + '/A/*', 'properties': {'aRecords': [{'ipv4Address': PLATFORM['privateIp']}]}}
        runtime = {**resources['identity'][0], 'id': RUNTIME,
                   'properties': {'tenantId': CONFIG['tenantId'], 'clientId': RUNTIME_CLIENT,
                                  'principalId': RUNTIME_PRINCIPAL}}
        arm = Mock()
        arm.request.side_effect = [{'statusCode': 200, 'body': body} for body in (environment, app, runtime, link, record)]
        self.assertEqual(verify_pii_platform(CONFIG, arm), PLATFORM)

    def test_image_changes_preserve_existing_grants_and_keys(self):
        original, grants = self.deploy()
        for digest in ['sha256:' + '3' * 64, DIGEST]:
            app, updated = self.deploy(imageDigest=digest)
            container, = app['properties']['template']['containers']
            self.assertEqual(container['image'], 'registry.invalid/pii-relay@' + digest)
            container['image'] = 'registry.invalid/pii-relay@' + DIGEST
            self.assertEqual(app, original)
            self.assertEqual(updated, grants)
        self.assertEqual({item['name']: item['secretRef'] for item in container['env'] if 'secretRef' in item},
                         {'PII_INGRESS_KEY': 'pii-ingress-key', 'PII_RECEIPT_KEY': 'pii-receipt-key'})
        env = {item['name']: item['value'] for item in container['env'] if 'value' in item}
        self.assertEqual(env['AZURE_CLIENT_ID'], RUNTIME_CLIENT)
        self.assertEqual(env['PII_COSMOS_DATABASE'], 'cosmos-sample-test-masking')
        self.assertEqual(env['PII_COSMOS_CONTAINER'], 'receipts')
        self.assertEqual(env['PII_COSMOS_ENDPOINT'], COSMOS)

    def test_runtime_roles_and_pull_condition(self):
        secret = '4633458b-17de-408a-b874-0445c86b69e6'
        openai = '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
        reader = compile_bicep('infra/modules/container-apps/registry-abac.bicep')['variables']['repositoryReaderRole']
        language = 'Microsoft.CognitiveServices/accounts/aif-sample-test-language'
        creative = 'Microsoft.CognitiveServices/accounts/aif-sample-test-creative'
        expected = [
            (PULL_PRINCIPAL, 'Microsoft.ContainerRegistry/registries/crsampletestapp', reader),
            (RUNTIME_PRINCIPAL, 'Microsoft.KeyVault/vaults/kv-sample-test-api/secrets/core-pii-ingress-key', secret),
            (RUNTIME_PRINCIPAL, 'Microsoft.KeyVault/vaults/kv-sample-test-app/secrets/core-pii-receipt-key', secret),
            (RUNTIME_PRINCIPAL, language, '7628b7b8-a8b2-4cdc-b46f-e9b35248918e'),
            (RUNTIME_PRINCIPAL, language, openai), (RUNTIME_PRINCIPAL, creative, openai),
        ]
        for options in ({}, {'grantCreativeModelsAccess': True}):
            if options:
                expected.append((RUNTIME_PRINCIPAL, creative, 'a97b65f3-24c7-4388-baec-2e87135dc908'))
            _, resources = self.deploy(**options)
            roles = [row for row in resources['access'] if row['type'] == 'Microsoft.Authorization/roleAssignments']
            self.assertEqual(len(roles) + 1, len(resources['access']))
            self.assertCountEqual(
                [(role['properties']['principalId'], role['scope'], role['properties']['roleDefinitionId']) for role in roles],
                [(principal, SVC + scope, SUB + '/providers/Microsoft.Authorization/roleDefinitions/' + role)
                 for principal, scope, role in expected])
            pull, = [role['properties'] for role in roles if role['properties']['principalId'] == PULL_PRINCIPAL]
            self.assertEqual(pull['conditionVersion'], '2.0')
            self.assertEqual(pull['condition'].count('StringEqualsIgnoreCase'), 1)
            self.assertIn("StringEqualsIgnoreCase 'pii-relay'", pull['condition'])

    def test_receipt_assignment_matches_current_foundation(self):
        _, resources = self.deploy()
        kind = 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments'
        grant, = [item for item in resources['access'] if item['type'] == kind]
        params = {'stem': CONFIG['resourceStem'], '__group': group('svc')}
        names = {item['type']: resolve(self.receipts, item['name'], params)
                 for item in template_resources(self.receipts)}
        base = 'Microsoft.DocumentDB/databaseAccounts'
        account, database, container = names[base + '/sqlDatabases/containers'].split('/')
        role_account, role = names[base + '/sqlRoleDefinitions'].split('/')
        self.assertEqual(role_account, account)
        account_id = SVC + base + '/' + account
        self.assertEqual(grant['properties'], {
            'principalId': RUNTIME_PRINCIPAL,
            'roleDefinitionId': f'{account_id}/sqlRoleDefinitions/{role}',
            'scope': f'{account_id}/dbs/{database}/colls/{container}',
        })

    def test_scaling_and_health(self):
        app, _ = self.deploy(cpu=2, minReplicas=2, maxReplicas=8, concurrentRequests=12)
        template = app['properties']['template']
        scale = template['scale']
        self.assertEqual((scale['minReplicas'], scale['maxReplicas']), (2, 8))
        rules = {item['name']: item for item in scale['rules']}
        self.assertEqual(rules['requests']['http']['metadata']['concurrentRequests'], '12')
        self.assertEqual([rules[key]['custom']['metadata']['value'] for key in ('cpu', 'memory')], ['70', '75'])
        container, = template['containers']
        self.assertEqual(container['resources'], {'cpu': 2, 'memory': '4Gi'})
        self.assertCountEqual([item['type'] for item in container['probes']], ['Startup', 'Readiness', 'Liveness'])
        for probe in container['probes']:
            self.assertEqual(probe['httpGet'], {'scheme': 'HTTP', 'port': 8080, 'path': '/healthz'})

    def test_invalid_inputs_fail_before_granting_access(self):
        digest = self.main['parameters']['imageDigest']
        self.assertEqual((digest['minLength'], digest['maxLength']), (71, 71))
        for changed in ({'imageDigest': DIGEST.upper()}, {'imageDigest': DIGEST[:-1] + 'z'},
                        {'imageDigest': DIGEST.replace('sha256', 'SHA256')}, {'minReplicas': 3},
                        {'platform': {**PLATFORM, 'environmentId': 'unknown'}},
                        {'platform': {**PLATFORM, 'backendHost': 'unknown.invalid'}},
                        {'service_group': {**group('svc'), 'tags': group('id')['tags']}},
                        {'identity_group': {**group('id'), 'tags': group('svc')['tags']}}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.deploy(**changed)
