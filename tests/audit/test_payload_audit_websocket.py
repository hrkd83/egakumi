"""監査中継で Responses を受け付ける直前の設定照合を合成 ARM 応答で検証する。"""
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from deployment.helpers import payload_audit as audit
from deployment.helpers import pii_platform, responses_catalog
from deployment.helpers.apim_naming import apim_name
from deployment.helpers.registry_naming import registry_name
from deployment.helpers.responses_endpoint import responses_socket_open
from deployment.helpers.tags import resource_tags
from tests.deployment import test_pii_routing as routes


class AuditWebSocketTests(unittest.TestCase):
    def setUp(self):
        self.arm = routes.CurrentRouting()
        self.arm.setUp()
        self.arm.socket(self.arm.publish())
        self.arm.entries['/apis'] = [{'id': routes.APIM + path, 'properties': self.arm.entries[path]}
                                     for path in (routes.HTTP, routes.WS)]
        config = self.arm.config
        config['network'] = {'subnetPrefixes': {'pii': '203.0.113.0/26', 'relay': '203.0.113.64/26'}}
        config['publishApis'] = True
        config['apiDefinitions'][0].update(backendService='foundryOpenAi', path='models/openai/v1')
        groups = config['resourceGroupNames']
        groups['monitor'] = 'rg-test-sample-monitor'
        prefix = '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/'
        environment = '/providers/Microsoft.App/managedEnvironments/cae-test-sample-audit'
        self.plan = {
            'location': config['location'], 'tags': resource_tags(config, 'svc'),
            'indexTags': resource_tags(config, 'monitor'),
            'appName': 'ca-test-sample-audit', 'jobName': 'caj-test-sample-audit-index',
            'environmentName': 'cae-test-sample-audit', 'indexEnvironmentName': 'cae-test-sample-audit-index',
            'environmentId': prefix + groups['svc'] + environment,
            'indexEnvironmentId': prefix + groups['monitor'] + environment + '-index',
            'apimGatewayHost': apim_name(config) + '.azure-api.net',
            'backendRouteName': 'audit', 'backendHost': 'audit.aca.example.com', 'defaultDomain': 'aca.example.com',
            'registryServer': registry_name(config['resourceStem']) + '.azurecr.io',
            'eventHubName': 'audit', 'eventHubNamespace': 'events', 'eventHubHost': 'events.example.com',
            'storageUrl': 'https://storage.example.com/', 'pullIdentityId': '<IMAGE_PULL_ID>',
            'relay': {}, 'indexer': {}, 'capacity': {}, 'replayDays': 1,
        }
        self.outputs = {
            'payloadAuditBootstrap': {'plan': self.plan, 'resourceGroup': groups['svc'],
                                      'indexResourceGroup': groups['monitor']},
            'gatewayPlan': {'auditBackendHost': self.plan['backendHost']},
        }
        self.workspace = Mock(params=Path('params.local.json'))
        self.workspace.checked.side_effect = lambda path: path
        self.build = self.enterContext(patch.object(audit, '_build_image', return_value='sha256:' + 'a' * 64))
        self.deploy = self.enterContext(patch.object(audit, '_deploy_workload'))
        self.platform = self.enterContext(patch.object(pii_platform, 'verify_pii_platform', return_value=routes.PLATFORM))
        self.enterContext(patch('deployment.lifecycle.run', return_value={}))

    def apply(self, config=None):
        audit.deploy_workloads(config or self.arm.config, self.outputs, self.arm, Mock(), self.workspace)

    def test_standby_before_the_first_gateway_publication_does_not_require_pii_or_api_creation(self):
        self.arm.entries = {'/apis': []}
        self.arm.config.update(publishApis=False, apiDefinitions=[])
        for active in (False, True):
            self.arm.config['gateway']['piiRelayEnabled'] = active
            self.arm.requests.clear()
            self.apply()
            self.assertEqual(self.arm.requests, ['', '/apis', routes.WS])
            self.assertIs(self.deploy.call_args_list[-2].args[3]['plan']['responsesWebSocketEnabled'], True)
        self.platform.assert_not_called()
        self.workspace.checked.assert_not_called()

    def test_standby_requires_both_subnets_and_the_selected_internal_apim(self):
        self.arm.config['gateway']['piiRelayEnabled'] = False
        for name in ('pii', 'relay'):
            prefixes = self.arm.config['network']['subnetPrefixes']
            with patch.dict(prefixes), self.subTest(subnet=name), self.assertRaisesRegex(ValueError, 'subnets'):
                del prefixes[name]
                self.apply()
        self.build.assert_not_called()
        self.arm.entries = {'/apis': []}
        for obj, change in ((self.arm.service['tags'], {'module': 'other'}),
                            (self.arm.service['properties'], {'virtualNetworkType': 'External'})):
            with patch.dict(obj, change), self.assertRaises(ValueError):
                self.apply()
        self.deploy.assert_not_called()

    def test_unverified_existing_route_cannot_be_treated_as_standby(self):
        self.arm.config['gateway']['piiRelayEnabled'] = False
        with self.assertRaisesRegex(ValueError, 'PII relay'):
            self.apply()
        self.arm.config['gateway']['piiRelayEnabled'] = True
        for change in ({'serviceUrl': 'wss://other.invalid/internal/responses-ws'}, {'path': 'wrong'},
                       {'type': 'http'}, {'displayName': 'Unrelated'}):
            with self.subTest(change=change), patch.dict(self.arm.entries[routes.WS], change), self.assertRaises(ValueError):
                self.apply()
        for key in (routes.WS, '/apis'):
            with patch.dict(self.arm.entries), self.subTest(missing=key), self.assertRaises(ValueError):
                if key == '/apis':
                    self.arm.entries[key] = []
                else:
                    del self.arm.entries[key]
                self.apply()
        self.deploy.assert_not_called()

    def test_closed_socket_allows_only_managed_or_unfinished_preparation(self):
        self.arm.config['gateway']['piiRelayEnabled'] = False
        self.arm.entries[routes.WS]['serviceUrl'] = 'wss://disabled.invalid/internal/responses-ws'
        self.apply()
        self.deploy.reset_mock()
        for key, value in ((routes.WS + routes.POLICY, '<policies/>'),
                           (routes.WS + '/policies/policy', '<policies/>'),
                           (routes.WS + '/products', ['/products/another']),
                           (routes.WS + '/revisions', [])):
            with self.subTest(key=key), patch.dict(self.arm.entries, {key: value}), self.assertRaises(ValueError):
                self.apply()
        del self.arm.entries[routes.WS + routes.POLICY]
        with self.assertRaisesRegex(ValueError, 'without a handshake'):
            self.apply()
        self.deploy.assert_not_called()
        self.arm.entries[routes.WS + '/products'] = []
        self.apply()
        self.platform.assert_not_called()

    def test_all_api_pages_occupying_the_internal_path_are_checked_before_deployment(self):
        first = routes.APIM + '/apis?api-version=2025-09-01-preview'
        second = 'https://management.azure.com' + first + '&$skip=2'
        item = {'id': routes.APIM + '/apis/another', 'properties': {}}
        link = second
        original = self.arm.request

        def request(method, path, headers=None):
            self.assertEqual(method, 'GET')
            if path == second:
                return {'statusCode': 200, 'body': {'value': [item]}}
            result = original(method, path, headers)
            if path == first:
                result['body']['count'] = 3
                result['body']['nextLink'] = link
            return result

        self.arm.request = request
        for path in ('', '/', '/internal/', 'INTERNAL/Responses-WS', 'internal/%72esponses-ws', '*'):
            item['properties']['path'] = path
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'reserved'):
                self.apply()
        item['properties']['path'] = 'internal/other'
        self.assertTrue(responses_socket_open(self.arm.config, self.arm))
        for link in (first, second.replace('management.azure.com', 'other.invalid'), second + '&$filter=other',
                     second.replace('/apis?', '/products?'), second.replace('2025-09-01-preview', '2024-05-01')):
            with self.subTest(link=link), self.assertRaisesRegex(ValueError, 'continuation'):
                self.apply()
        link = None
        with self.assertRaisesRegex(ValueError, 'Incomplete'):
            self.apply()
        self.deploy.assert_not_called()

    def test_incomplete_and_duplicate_api_inventory_is_not_a_vacant_path(self):
        self.arm.entries.pop(routes.WS)
        row = self.arm.entries['/apis'][0]
        for rows in ([{}], [row, row], [{**row, 'id': 'other'}], [{**row, 'properties': {}}]):
            self.arm.entries['/apis'] = rows
            with self.assertRaises(ValueError):
                self.apply()
        self.deploy.assert_not_called()

    def test_resolves_standard_publication_before_checking_effective_policies(self):
        pending = {**self.arm.config, 'apiDefinitions': []}
        with patch.object(responses_catalog, 'resolve_websocket_configuration', return_value=self.arm.config) as resolve:
            self.apply(pending)
            resolve.assert_called_once_with(pending, self.arm, self.workspace.params)
        self.workspace.checked.assert_called_once_with(self.workspace.params)
        self.platform.assert_called_once_with(self.arm.config, self.arm)
        self.assertIn(routes.WS + routes.POLICY, self.arm.requests)
        self.assertIn('/policyFragments/core-common-authentication', self.arm.requests)
        self.assertIn('/policyFragments/core-rate-limit', self.arm.requests)
        relay, index = self.deploy.call_args_list
        self.assertIs(relay.args[3]['plan']['responsesWebSocketEnabled'], True)
        self.assertNotIn('responsesWebSocketEnabled', index.args[3]['plan'])
        self.assertEqual(pending['apiDefinitions'], [])

    def test_rejects_policy_change_during_image_build(self):
        def build(*args):
            if args[-1] == 'processor':
                self.arm.entries[routes.WS + routes.POLICY] = self.arm.handshake.replace('core-rate-limit', 'other')
            return 'sha256:' + 'a' * 64

        self.build.side_effect = build
        with self.assertRaisesRegex(ValueError, 'handshake'):
            self.apply()
        self.deploy.assert_not_called()

    def test_rejects_missing_grants_or_changed_limits_before_switching(self):
        for key, value in [(routes.WS + '/products', []), ('/policyFragments/core-common-authentication', '<fragment/>'),
                           ('/policyFragments/core-rate-limit', '<fragment/>')]:
            with self.subTest(key=key), patch.dict(self.arm.entries, {key: value}), self.assertRaises(ValueError):
                self.apply()
        self.arm.config['gateway']['authentication']['entra']['userLimits']['tokensPerMinute'] = 100
        with self.assertRaisesRegex(ValueError, 'token limits'):
            self.apply()
        self.deploy.assert_not_called()

    def test_cannot_redirect_relay_to_unverified_gateway(self):
        self.plan['apimGatewayHost'] = 'other.example.com'
        with self.assertRaisesRegex(ValueError, 'selected APIM'):
            self.apply()
        self.build.assert_not_called()
        self.deploy.assert_not_called()

    def test_unavailable_configuration_blocks_opening_but_not_disabling(self):
        with patch.object(responses_catalog, 'resolve_websocket_configuration', side_effect=ValueError('unavailable')):
            with self.assertRaisesRegex(ValueError, 'unavailable'):
                self.apply()
            self.deploy.assert_not_called()
            self.assertIn('/apis', self.arm.requests)
            self.arm.requests.clear()
            self.arm.config['gateway']['responsesWebSocketEnabled'] = False
            self.apply()
        self.assertIs(self.deploy.call_args_list[0].args[3]['plan']['responsesWebSocketEnabled'], False)
        self.platform.assert_not_called()
        self.assertEqual(self.arm.requests, [])
