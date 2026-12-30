"""合成の配備を使い、手動追加、廃止、ページ欠落、アプリ設定の保持を確認する。"""
from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import Mock, patch

from deployment.helpers import responses_catalog as rc
from deployment.helpers.registry_naming import registry_name
from operations import sync_responses_catalog as sync

CONFIG = {'productName': 'sample', 'environmentName': 'test', 'resourceStem': 'test-sample',
          'subscriptionId': '<AZURE_SUBSCRIPTION_ID>', 'resourceGroupNames': {'svc': 'rg-test-sample-svc'}}
ACCOUNT = rc.ai_account_ids(CONFIG)[rc.LANGUAGE_ACCOUNT_KEY]
STATE = {'serviceResourceIds': {rc.LANGUAGE_ACCOUNT_KEY: ACCOUNT}}
SERVICE = {'id': ACCOUNT, 'tags': {'azd-product': 'sample', 'azd-env-name': 'test'}}
NEXT = 'https://management.azure.com' + ACCOUNT + '/deployments?api-version=' + rc.ARM_VERSION + '&$skiptoken=synthetic'
OLD = [{'name': 'retired', 'model': 'old', 'version': '1'}]
NEW = [{'name': 'custom', 'model': 'sample-model', 'version': '2'}]


def deployment(name='custom', flag='true', state='Succeeded', *, model='sample-model'):
    return {'name': name, 'id': ACCOUNT + '/deployments/' + name,
            'properties': {'provisioningState': state, 'model': {'name': model, 'version': '2'},
                           'capabilities': {'responses': flag} if flag is not None else {}}}


def inventory(*pages, service=SERVICE):
    arm = Mock()
    arm.request.side_effect = [{'statusCode': 200, 'body': body} for body in (service, *pages)]
    return arm


def audit_relay(config):
    from deployment.helpers.apim_naming import apim_name
    from deployment.helpers.current_foundation import _prefix

    prefix = _prefix(config, 'svc') + 'Microsoft.App/'
    settings = [{'name': 'APIM_GATEWAY_HOST', 'value': apim_name(config) + '.azure-api.net'},
                {'name': rc.WEBSOCKET_ENV, 'value': 'true'}]
    return {'name': 'ca-test-sample-audit', 'id': prefix + 'containerApps/ca-test-sample-audit',
            'type': 'Microsoft.App/containerApps', 'tags': {**SERVICE['tags'], 'module': 'svc'},
            'location': config['location'], 'properties': {
                'environmentId': prefix + 'managedEnvironments/cae-test-sample-audit',
                'configuration': {'activeRevisionsMode': 'Single'},
                'runningStatus': 'Running', 'provisioningState': 'Succeeded',
                'latestRevisionName': 'r1', 'latestReadyRevisionName': 'r1',
                'template': {'containers': [{'name': 'relay', 'env': settings}]}}}


class CatalogTests(unittest.TestCase):
    def test_catalog_requires_opt_in_and_the_ready_pii_apim_audit_chain(self):
        from deployment.helpers import pii_platform, pii_routing
        api = {'name': rc.API_NAME, 'path': 'models/openai/v1', 'backendService': 'foundryOpenAi',
               'released': True, 'subscriptionKeyHeader': 'api-key',
               'operations': [{'name': rc.OPERATION, 'urlTemplate': '/responses', 'method': 'POST',
                               'piiMasking': 'responses'}]}
        config = {**CONFIG, 'publishApis': True, 'apiDefinitions': [api],
                  'gateway': {'piiRelayEnabled': True, 'responsesWebSocketEnabled': True},
                  'services': {'apimInstanceId': 'sample'}, 'location': 'test'}
        relay = audit_relay(config)
        props = relay['properties']
        settings = props['template']['containers'][0]['env']
        arm = Mock()
        arm.request.return_value = {'statusCode': 200, 'body': relay}
        with patch.object(pii_platform, 'verify_pii_platform') as pii, \
                patch.object(pii_routing, 'verify_routing') as ws:
            for gateway in ({}, {'responsesWebSocketEnabled': True},
                            {'responsesWebSocketEnabled': 'true', 'piiRelayEnabled': True}):
                self.assertFalse(rc.prefer_websockets({**config, 'gateway': gateway}, arm))
            for change in ({'apiDefinitions': []}, {'publishApis': False},
                           {'apiDefinitions': [{**api, 'operations': []}]}):
                self.assertFalse(rc.prefer_websockets({**config, **change}, arm))
            pii.assert_not_called()
            ws.side_effect = ValueError('Explicit token limits require the Responses HTTP route')
            self.assertFalse(rc.prefer_websockets(config, arm))
            arm.request.assert_not_called()
            ws.side_effect = None
            self.assertTrue(rc.prefer_websockets(config, arm))
            ws.assert_called_with(config, arm, pii.return_value, provision_socket=True, after=True)
            for changed in ({'latestReadyRevisionName': 'r0'}, {'runningStatus': 'Stopped'},
                            {'environmentId': 'other'}):
                with patch.dict(props, changed):
                    self.assertFalse(rc.prefer_websockets(config, arm))
            for value in ('false', 'TRUE', ''):
                with patch.dict(settings[-1], value=value):
                    self.assertFalse(rc.prefer_websockets(config, arm))
            settings.append(settings[-1])
            self.assertFalse(rc.prefer_websockets(config, arm))

    def test_websocket_preference_tracks_actual_handshake_and_user_limits(self):
        from deployment.helpers import pii_platform
        from tests.deployment import test_pii_routing as routing

        arm = routing.CurrentRouting()
        arm.setUp()
        config = arm.config
        config['publishApis'] = True
        config['apiDefinitions'][0].update(path='models/openai/v1', backendService='foundryOpenAi')
        arm.socket(arm.publish())
        relay = audit_relay(config)
        transport = Mock()
        def read(method, path, headers=None):
            if path.split('?')[0] == relay['id']:
                self.assertEqual(method, 'GET')
                return {'statusCode': 200, 'body': relay}
            return arm.request(method, path, headers=headers)
        transport.request.side_effect = read
        with patch.object(pii_platform, 'verify_pii_platform', return_value=routing.PLATFORM):
            self.assertTrue(rc.prefer_websockets(config, transport))
            limits = config['gateway']['authentication']['entra']['userLimits']
            for change in ({'tokensPerMinute': 100}, {'tokenQuota': {'tokens': 100, 'period': 'Daily'}}):
                with self.subTest(change=change), patch.dict(limits, change):
                    self.assertFalse(rc.prefer_websockets(config, transport))
            with patch.dict(arm.entries, {routing.WS + routing.POLICY: '<policies />'}):
                self.assertFalse(rc.prefer_websockets(config, transport))
            with patch.dict(arm.entries, {routing.WS + '/products': []}):
                self.assertFalse(rc.prefer_websockets(config, transport))

    def test_only_broker_gets_verified_openai_placement(self):
        eligible = deployment('alias', model='gpt-6-sol')
        eligible['properties']['model'].update(format='OpenAI', version='2026-09-22')
        eligible['sku'] = {'name': 'GlobalStandard'}
        other = copy.deepcopy(eligible)
        other.update(name='other', id=ACCOUNT + '/deployments/other')
        other['properties']['model']['format'] = 'synthetic'
        arm = inventory({'value': [eligible, other, deployment()]}, service={**SERVICE, 'location': 'japaneast'})
        models = rc.read_models(CONFIG, STATE, arm)
        availability = json.dumps({'schemaVersion': 1, 'apis': {rc.API_NAME: {rc.OPERATION: []}}})
        portal = json.loads(rc.portal_catalog(availability, models))
        broker = json.loads(rc.broker_catalog(models))['models']
        self.assertEqual(broker[0], {'name': 'alias', 'model': 'gpt-6-sol', 'version': '2026-09-22',
                                    'location': 'japaneast', 'sku': 'GlobalStandard'})
        self.assertTrue(all('sku' not in row and 'location' not in row for row in broker[1:]))
        self.assertTrue(all('sku' not in row and 'location' not in row for row in portal['responses']))
        self.assertEqual(portal['apis'][rc.API_NAME][rc.OPERATION], [row['name'] for row in broker])
        self.assertNotIn('sku', rc.read_models(CONFIG, STATE, inventory({'value': [eligible]}))[0])

    def test_router_then_numeric_generation_and_variant_across_pages(self):
        names = ['model-router', 'gpt-6.10-luna', 'gpt-6.9-astra', 'gpt-6.1-sol',
                 'gpt-6-astra', 'gpt-6-sol', 'gpt-6-terra', 'gpt-6-luna', 'gpt-5.6-sol', 'gpt-5.5']
        items = [deployment(name, model=name) for name in reversed(names)]
        arm = inventory({'value': items[:5], 'nextLink': NEXT}, {'value': items[5:]})
        models = rc.read_models(CONFIG, STATE, arm)
        self.assertEqual([row['name'] for row in models], names)
        self.assertEqual(json.loads(rc.broker_catalog(models))['models'], models)
        availability = json.dumps({'schemaVersion': 1, 'apis': {rc.API_NAME: {rc.OPERATION: []}}})
        portal = json.loads(rc.portal_catalog(availability, models))
        self.assertEqual(portal['apis'][rc.API_NAME][rc.OPERATION], names)
        self.assertEqual(portal['responses'], models)

    def test_aliases_and_unrecognized_models_keep_a_stable_order(self):
        items = [deployment('alias', model='model-router'), deployment('model-router', model='model-router'),
                 deployment('z', model='GPT-6-Astra'), deployment('b', model='gpt-6.0-astra'),
                 deployment('a', model='gpt-6-luna'), deployment('extra', model='gpt-6-other'),
                 deployment('another'), deployment('custom')]
        for page in (items, items[::-1]):
            models = rc.read_models(CONFIG, STATE, inventory({'value': page}))
            self.assertEqual([row['name'] for row in models],
                             ['model-router', 'alias', 'b', 'z', 'a', 'extra', 'another', 'custom'])

    def test_only_successful_responses_deployments_on_all_pages(self):
        arm = inventory({'value': [deployment('z-name', True), deployment('no', 'false'),
                                   deployment('wait', True, 'Creating')], 'nextLink': NEXT},
                        {'value': [deployment(), deployment('unknown', None), deployment('other', False)]})
        models = rc.read_models(CONFIG, STATE, arm)
        self.assertEqual(models, NEW + [{**NEW[0], 'name': 'z-name'}])
        self.assertEqual(arm.request.call_args.args, ('GET', NEXT))
        self.assertEqual([call.args[0] for call in arm.request.call_args_list], ['GET'] * 3)

    def test_rejects_foreign_repeated_or_incomplete_pages(self):
        for link in (NEXT.replace('management.azure.com', 'example.invalid'), NEXT.replace('accounts/', 'other/'),
                     NEXT.replace('api-version=', 'bad-version='), ''):
            arm = inventory({'value': [deployment()], 'nextLink': link})
            with self.subTest(link=link), self.assertRaises(ValueError):
                rc.read_models(CONFIG, STATE, arm)
            self.assertEqual(arm.request.call_count, 2)
        for second in ({'value': [], 'nextLink': NEXT}, {}, {'value': [deployment('CUSTOM')]}):
            with self.subTest(second=second), self.assertRaises(ValueError):
                rc.read_models(CONFIG, STATE, inventory({'value': [deployment()], 'nextLink': NEXT}, second))

    def test_bad_identity_capability_or_version_aborts_instead_of_partial_list(self):
        bad = deployment('missing-version')
        del bad['properties']['model']['version']
        for item in (bad, deployment('invalid', 'unknown'), deployment('invalid', 1),
                     {**deployment('invalid'), 'id': None},
                     {**deployment('foreign'), 'id': ACCOUNT + '/deployments/another'}):
            with self.subTest(item=item), self.assertRaises(ValueError):
                rc.read_models(CONFIG, STATE, inventory({'value': [deployment(), item]}))

    def test_ownership_checked_before_listing(self):
        with self.assertRaises(ValueError):
            rc.read_models(CONFIG, {'serviceResourceIds': {rc.LANGUAGE_ACCOUNT_KEY: ACCOUNT + '-wrong'}}, Mock())
        arm = Mock()
        for override in ({'tags': {}}, {'tags': ['invalid']}, {'id': None}):
            arm.reset_mock()
            arm.request.return_value = {'statusCode': 200, 'body': {**SERVICE, **override}}
            with self.subTest(override=override), self.assertRaises(ValueError):
                rc.read_models(CONFIG, STATE, arm)
            self.assertEqual(arm.request.call_count, 1)

    def test_empty_requires_explicit_retirement(self):
        with self.assertRaises(ValueError):
            rc.read_models(CONFIG, STATE, inventory({'value': []}))
        self.assertEqual(rc.read_models(CONFIG, STATE, inventory({'value': []}), allow_empty=True), [])

    def test_catalog_route_requires_its_configured_account(self):
        api = {'name': rc.API_NAME, 'path': 'models/openai/v1', 'backendService': 'foundryOpenAi',
               'operations': [{'name': rc.OPERATION, 'urlTemplate': '/responses'}]}
        self.assertTrue(rc.uses_responses({'apiDefinitions': [api]}))
        self.assertFalse(rc.uses_responses({'apiDefinitions': [{**api, 'operations': []}]}))
        with self.assertRaises(ValueError):
            rc.uses_responses({'apiDefinitions': [{**api, 'foundry': 'foundryAudio'}]})


def application(role, env, value):
    image = registry_name(CONFIG['resourceStem']) + '.azurecr.io/' + role + '@sha256:' + 'a' * 64
    return {'id': role, 'etag': 'synthetic', 'properties': {
        'latestRevisionName': 'r1', 'latestReadyRevisionName': 'r1', 'provisioningState': 'Succeeded',
        'configuration': {'activeRevisionsMode': 'Single'},
        'template': {'containers': [{'image': image, 'name': role, 'env': [
            {'name': env, 'value': value}, {'name': 'SHARED', 'secretRef': 'synthetic-ref'}]}]}}}


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.ctx = Mock(config=CONFIG, state=STATE, transport=inventory({'value': [deployment()]}))
        self.ctx.service_id.side_effect = lambda key: ACCOUNT if key == rc.LANGUAGE_ACCOUNT_KEY else '/synthetic/apim'
        portal = {'schemaVersion': 1, 'apis': {rc.API_NAME: {
            rc.OPERATION: ['retired'], 'chat-completions': ['chat-only']}}, 'responses': OLD}
        self.apps = {'credential-broker': application('credential-broker', rc.BROKER_ENV, rc.broker_catalog(OLD)),
                     'portal': application('portal', rc.PORTAL_ENV, json.dumps(portal))}
        self.ctx.verify_resource.side_effect = self.read
        self.ctx.request.side_effect = self.write
        self.broker_wait = self.enterContext(patch.object(sync, 'wait_for_application'))
        self.portal_wait = self.enterContext(patch.object(sync, 'wait_application'))

    def read(self, target, api, kind):
        if kind.endswith('backends'):
            name = ACCOUNT.rsplit('/', 1)[-1]
            return {'properties': {'url': f'https://{name}.openai.azure.com/openai/v1'}}
        return copy.deepcopy(self.apps['portal' if target.endswith('-portal') else 'credential-broker'])

    def write(self, method, rid, api, body, headers):
        self.assertEqual(method, 'PATCH')
        self.assertEqual(headers, {'If-Match': 'synthetic'})
        self.assertEqual(list(body['properties']['template']), ['containers'])
        self.apps[rid]['properties']['template'].update(body['properties']['template'])
        return {'statusCode': 202}

    def test_plan_no_writes_and_execute_changes_only_catalogs(self):
        self.assertEqual(sync.synchronize(self.ctx)['applications'], ['credential-broker', 'portal'])
        self.ctx.request.assert_not_called()
        self.assertEqual(self.ctx.record.call_args.args[1]['status'], 'planned')
        self.ctx.transport = inventory({'value': [deployment()]})
        self.assertEqual(sync.synchronize(self.ctx, execute=True)['updated'], ['credential-broker', 'portal'])
        self.assertEqual(self.broker_wait.call_args.kwargs['previous_revision'], 'r1')
        broker = json.loads(self.broker_wait.call_args.kwargs['expected_catalog'])
        portal = json.loads(self.portal_wait.call_args.kwargs['expected_model_availability'])
        self.assertEqual(broker, {'schemaVersion': 1, 'models': NEW})
        self.assertEqual(portal['responses'], NEW)
        self.assertEqual(portal['apis'][rc.API_NAME], {rc.OPERATION: ['custom'], 'chat-completions': ['chat-only']})
        for app in self.apps.values():
            self.assertEqual(sync._container(app)['env'][1], {'name': 'SHARED', 'secretRef': 'synthetic-ref'})
        self.ctx.transport = inventory({'value': [deployment()]})
        self.assertEqual(sync.synchronize(self.ctx, execute=True)['updated'], [])
        self.assertEqual(self.ctx.request.call_count, 2)
        self.assertEqual(self.broker_wait.call_count, 2)
        self.assertEqual(self.portal_wait.call_count, 2)
        self.assertIsNone(self.broker_wait.call_args.kwargs['previous_revision'])

    def test_catalog_preference_can_be_switched_without_changing_the_model_list(self):
        with patch.object(rc, 'prefer_websockets', return_value=True):
            result = sync.synchronize(self.ctx, execute=True)
        self.assertTrue(result['preferWebsockets'])
        broker = self.apps['credential-broker']
        self.assertEqual(sync._setting(broker, rc.WEBSOCKET_ENV)['value'], 'true')
        self.assertTrue(self.broker_wait.call_args.kwargs['expected_websocket'])
        self.ctx.transport = inventory({'value': [deployment()]})
        result = sync.synchronize(self.ctx, execute=True)
        self.assertEqual(result['updated'], ['credential-broker'])
        self.assertFalse(result['preferWebsockets'])
        self.assertFalse(self.broker_wait.call_args.kwargs['expected_websocket'])
        self.assertEqual([r['name'] for r in sync._container(self.apps['credential-broker'])['env']],
                         [rc.BROKER_ENV, 'SHARED'])

    def test_independent_sync_expands_standard_apis_and_checks_current_routing(self):
        from deployment.helpers import configuration, current_foundation, foundry_receipt, pii_platform, pii_routing
        from deployment.helpers.foundry_accounts import foundry_account_ids
        from tests import REPOSITORY
        from tests.deployment.configuration.test_standard_apis import standard_fixture

        source, state = standard_fixture(product_name='sample')
        source['publishApis'] = True
        source['network']['subnetPrefixes']['pii'] = json.loads(
            (REPOSITORY / 'params/prod.example.json').read_text(encoding='utf-8')
        )['network']['subnetPrefixes']['pii']
        source['gateway'].update(piiRelayEnabled=True, responsesWebSocketEnabled=True)
        config = self.ctx.config = configuration.normalize_configuration(source)
        self.ctx.state = current_foundation.base_state(config)
        receipt = {key: config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem', 'capacityProfile',
                                                 'foundryLocations')}
        receipt.update(status='deployed', serviceResourceIds=foundry_account_ids(config),
                       foundryModels=state['foundryModels'], skippedFoundryModels=[])
        audit = audit_relay(config)
        with (patch.object(configuration, 'load_configuration_source', return_value=source) as load,
              patch.object(current_foundation, 'public_gateway') as gateway,
              patch.object(foundry_receipt, 'current_foundry_receipt', return_value=receipt) as current,
              patch.object(rc, 'read_models', return_value=NEW),
              patch.object(pii_platform, 'verify_pii_platform') as platform,
              patch.object(pii_routing, 'verify_routing') as routing,
              patch.object(current_foundation, '_owned', return_value=audit)):
            result = sync.synchronize(self.ctx, execute=True)
            self.assertTrue(result['preferWebsockets'])
            load.assert_called_once_with(self.ctx.config_path)
            gateway.assert_called_once_with(config, self.ctx.transport)
            current.assert_called_once()
            selected = routing.call_args.args[0]
            self.assertTrue(selected['apiDefinitions'])
            self.assertTrue(rc.uses_responses(selected))
            self.assertEqual(config['apiDefinitions'], [])
            self.assertNotIn('public', self.ctx.state['outputs']['endpoints'])
            routing.assert_called_once_with(selected, self.ctx.transport, platform.return_value,
                                            provision_socket=True, after=True)
            routing.side_effect = ValueError('The Responses handshake differs from the managed policy')
            fallback = sync.synchronize(self.ctx, execute=True)
            self.assertFalse(fallback['preferWebsockets'])
            self.assertEqual(fallback['updated'], ['credential-broker'])
            self.assertFalse(self.broker_wait.call_args.kwargs['expected_websocket'])
            routing.reset_mock()
            with patch.dict(source, publishApis=False):
                self.assertFalse(sync.synchronize(self.ctx)['preferWebsockets'])
            with patch.dict(source['services'], apimInstanceId='abcdef'):
                self.assertFalse(sync.synchronize(self.ctx)['preferWebsockets'])
            routing.assert_not_called()

    def test_legacy_application_stops_both_updates(self):
        settings = sync._container(self.apps['portal'])['env']
        old = json.loads(settings[0]['value'])
        del old['responses']
        settings[0]['value'] = json.dumps(old)
        with self.assertRaisesRegex(ValueError, 'Upgrade the Portal'):
            sync.synchronize(self.ctx, execute=True)
        self.ctx.request.assert_not_called()

    def test_recheck_before_update_stops_on_a_concurrent_release(self):
        original = self.read
        def changed(target, api, kind):
            result = original(target, api, kind)
            if target.endswith('-portal'):
                self.apps['credential-broker']['properties'].update(
                    latestRevisionName='r2', latestReadyRevisionName='r2')
            return result
        self.ctx.verify_resource.side_effect = changed
        with self.assertRaisesRegex(ValueError, 'changed before'):
            sync.synchronize(self.ctx, execute=True)
        self.ctx.request.assert_not_called()

    def test_failure_before_first_write_on_unready_second_application(self):
        self.apps['portal']['properties']['latestReadyRevisionName'] = 'previous'
        with self.assertRaises(ValueError):
            sync.synchronize(self.ctx, execute=True)
        self.ctx.request.assert_not_called()

    def test_failure_before_first_write_on_read_error(self):
        self.ctx.transport.request.side_effect = [{'statusCode': 403}]
        with self.assertRaises(ValueError):
            sync.synchronize(self.ctx, execute=True, allow_empty=True)
        self.ctx.request.assert_not_called()

    def test_only_unfinished_application_is_retried(self):
        self.ctx.request.side_effect = lambda *a, **k: self.write(*a, **k) if a[1] != 'portal' else {'statusCode': 409}
        with self.assertRaises(sync.OperationError):
            sync.synchronize(self.ctx, execute=True)
        self.ctx.request.side_effect = self.write
        self.ctx.transport = inventory({'value': [deployment()]})
        self.assertEqual(sync.synchronize(self.ctx, execute=True)['updated'], ['portal'])
        self.assertEqual([call.args[1] for call in self.ctx.request.call_args_list],
                         ['credential-broker', 'portal', 'portal'])
        self.assertEqual(self.broker_wait.call_count, 2)
