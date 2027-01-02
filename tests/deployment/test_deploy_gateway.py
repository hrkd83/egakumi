"""Gateway配備の順序、初回・更新の共通経路、秘密の保持を確認する。"""
import copy
from contextlib import ExitStack, contextmanager
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from uuid import NAMESPACE_URL, uuid5
from tests import REPOSITORY

ROOT = REPOSITORY
from deployment import deploy_gateway as gateway
from deployment.helpers.paths import local_paths
from deployment.helpers.apim_naming import apim_instance_id, apim_name
from deployment.helpers import credential_broker_lifecycle
from deployment.helpers.gateway_obo_identity import deployment_settings as gateway_obo_settings
from deployment.lifecycle import protected_json
from tests.deployment.test_credential_broker_initial_deployment import fixture as broker_fixture, DIGEST, ok
from tests.support.management_fixtures import client_core_outputs


RESPONSES_MODELS = [{'name': 'synthetic-deployment', 'model': 'synthetic-base', 'version': '1'}]
RESPONSES_CATALOG = json.dumps({'schemaVersion': 1, 'models': RESPONSES_MODELS}, separators=(',', ':'))


def fixture():
    """現行infraのgatewayFoundationと、配備済みbrokerの独立した合成出力。"""
    config, state = broker_fixture()
    # このfixtureはCLIの正規化をmockするため、現行の固定Firewall入力を使う。
    for field in ('snatPrivateRanges', 'idpsPrivateRanges'):
        config['network']['firewall'].pop(field, None)
    state['apimInstanceId'] = apim_instance_id(config)
    stem, groups = config['resourceStem'], config['resourceGroupNames']
    state['outputs']['gatewayFoundation'] = {
        **state['outputs']['gatewayFoundation'],
        'resourceGroup': groups['svc'], 'identityResourceGroup': groups['id'],
        'apimName': apim_name(config), 'vaultName': f'kv-{stem}-app',
        'apimVaultName': 'kv-' + stem + '-api',
        'schemaIdentity': copy.deepcopy(state['outputs']['credentialBroker']['schemaIdentity']),
        'sqlServer': 'sql-' + stem + '.database.windows.net',
        'sqlPrivateEndpointId': '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + groups['svc'] + '/providers/Microsoft.Network/privateEndpoints/pep-' + stem + '-sql',
        'environmentName': 'cae-' + stem, 'environmentDomain': 'environment.example.com',
        'brokerEnvironmentName': 'cae-' + stem + '-broker',
        'brokerEnvironmentId': credential_broker_lifecycle.broker_environment_id(config),
        'brokerEnvironmentDomain': 'synthetic-broker.fixture.' + 'azurecontainerapps.io',
        'brokerSubnetId': '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + groups['nw']
                          + '/providers/Microsoft.Network/virtualNetworks/vnet-' + stem + '/subnets/CredentialBrokerSubnet',
        'registryName': 'cr' + stem.replace('-', '') + 'app',
    }
    host = config['gateway']['publicHostName']
    state['outputs'].setdefault('ingressSecrets', {}).update(enabled=True, l7IngressEnabled=True, publicHostName=host)
    state['outputs'].update(client_core_outputs(config))
    return config, state


def speech_fixture():
    """正規化後のCLI境界を使うため、未展開tokenを独立した合成URLへ置き換える。"""
    definition = (ROOT / 'apps/api-gateway/apis/azure-speech-v1.json').read_text(encoding='utf-8')
    for marker, value in {
        '__SPEECH_TTS_BASE_URL__': 'https://speech-tts.example.invalid',
        '__SPEECH_STT_BASE_URL__': 'https://speech-stt.example.invalid',
        '__SPEECH_RESOURCE_ID__': '/subscriptions/11111111-1111-4111-8111-111111111111/resourceGroups/rg-fixture-svc/providers/Microsoft.CognitiveServices/accounts/speech-fixture',
    }.items():
        definition = definition.replace(marker, value)
    return json.loads(definition)


def deploy_release(config, state, values, templates, transport, **kwargs):
    values.setdefault('responsesCatalog', RESPONSES_CATALOG)

    def run_schema(selected, component, arm, identity, prepare, wait, *, image_digest):
        prepare()
        job = gateway.group_scope(selected) + '/providers/Microsoft.App/jobs/caj-' + selected['resourceStem'] + '-schema'
        response = arm.request('POST', job + '/start?api-version=' + gateway.APP_API, None)
        wait(selected, response['body']['name'], arm)

    return gateway.deploy_release(config, state, values, templates, transport, sql_migrate=run_schema, **kwargs)


class GatewayDeploymentTests(unittest.TestCase):
    def setUp(self):
        # These tests mock CLI subprocesses and clear the process environment.
        # Real Windows DACLs are exercised by the dedicated Serial suite;
        # POSIX runs retain actual private-file mode checks here.
        if os.name == 'nt':
            acl = mock.patch('deployment.helpers.private_permissions._windows_owner_acl')
            acl.start()
            self.addCleanup(acl.stop)

    def test_graph_obo_uses_the_api_app_and_selected_foundation_identity(self):
        config, state = fixture()
        foundation = state['outputs']['gatewayFoundation']
        auth = config['gateway'].setdefault('authentication', {})
        auth['credentialLogin'] = {'identity': {'clientId': config['subscriptionId']},
                                   'providerNames': ['graph-delegated']}
        entra = auth.setdefault('entra', {})
        entra['audience'] = '77777777-7777-4777-8777-777777777777'
        entra['requiredScope'] = 'Gateway.Invoke'
        with self.assertRaisesRegex(ValueError, 'selected foundation Graph OBO identity'):
            gateway_obo_settings(config, state)
        expected = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['id']}"
                    f"/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-{config['resourceStem']}-graph-obo")
        client = str(uuid5(NAMESPACE_URL, 'https://example.com/graph-obo/client'))
        principal = str(uuid5(NAMESPACE_URL, 'https://example.com/graph-obo/principal'))
        foundation['graphOboIdentity'] = {'id': expected, 'clientId': client, 'principalId': principal}
        self.assertEqual(gateway_obo_settings(config, state), {
            'tenantId': config['tenantId'], 'clientId': entra['audience'],
            'managedIdentityResourceId': expected, 'managedIdentityClientId': client,
            'managedIdentityPrincipalId': principal,
        })
        foundation['graphOboIdentity']['id'] = expected.replace('-graph-obo', '-portal-auth')
        with self.assertRaisesRegex(ValueError, 'selected foundation Graph OBO identity'):
            gateway_obo_settings(config, state)

    @contextmanager
    def isolated_cli(self, config, state):
        """実ファイル・Azureに書き込まず、公開入口の順序と失敗時の境界を検査する。"""
        with tempfile.TemporaryDirectory() as folder, ExitStack() as patches:
            folder = Path(folder).resolve()
            workspace = local_paths(config, folder)
            workspace.ensure()
            params, state_file = workspace.params, workspace.state / 'latest.json'
            params.write_text('original-user-input')
            protected_json(state_file, state)
            replacements = {
                'load_configuration_source': {**config, 'apiDefinitions': []},
                'resolve_publication_configuration': config,
                'current_foundry_receipt': None,
                'source_bundle': (b'public', 'source-hash'),
                'reusable_image': None,
                'run_json': {},
                'verify_existing_provider_registrations': None,
                'verify_foundation': None,
                'broker_secret': '',
                'build_image': DIGEST,
                'deploy_release': {'status': 'deployed'},
                'protected_json': None,
            }
            observed = {name: patches.enter_context(mock.patch.object(gateway, name, return_value=value))
                        for name, value in replacements.items()}
            observed['publication_plan'] = patches.enter_context(
                mock.patch.object(gateway.api_publication, 'prepare_plan', return_value={
                    'parameters': {'piiRelayHost': {'value': 'pii.example.invalid'}},
                    'apimId': gateway.group_scope(config) + '/providers/Microsoft.ApiManagement/service/' + gateway.apim_name(config)}))
            observed['pii_platform'] = patches.enter_context(mock.patch(
                'deployment.helpers.pii_platform.verify_pii_platform', return_value={'backendHost': 'pii.example.invalid'}))
            observed['pii_routing'] = patches.enter_context(mock.patch('deployment.helpers.pii_routing.verify_routing'))
            observed['verify_oidc_identity'] = patches.enter_context(
                mock.patch.object(gateway.credential_oidc_identity, 'verify_identity'))
            observed['transport'] = patches.enter_context(mock.patch.object(gateway, 'ArmTransport'))
            patches.enter_context(mock.patch('deployment.helpers.configuration.normalize_configuration', return_value=config))
            observed['application_state'] = patches.enter_context(
                mock.patch('deployment.helpers.current_foundation.application_state', return_value=state))
            observed['read_models'] = patches.enter_context(
                mock.patch.object(gateway.responses_catalog, 'read_models', return_value=copy.deepcopy(RESPONSES_MODELS)))
            patches.enter_context(mock.patch.object(gateway, 'REPOSITORY', folder))
            patches.enter_context(mock.patch.dict(os.environ, {'AZURE_ENV_NAME': config['environmentName'], 'PYTHONDONTWRITEBYTECODE': '1'}, clear=True))
            patches.enter_context(mock.patch('sys.stdout', new=io.StringIO()))
            arguments = ['--config', str(params), '--state-file', str(state_file),
                         '--output', str(workspace.state / 'gateway-plan.json'), '--execute']
            yield arguments, observed
            self.assertEqual(params.read_text(), 'original-user-input')

    def test_existing_core_state_requires_no_reprovision(self):
        config, state = fixture()
        original = copy.deepcopy(state)
        foundation = gateway.foundation_inputs(config, state)
        self.assertEqual(foundation['sqlServer'], 'sql-' + config['resourceStem'] + '.database.windows.net')
        self.assertEqual(foundation['schemaIdentity'], state['outputs']['credentialBroker']['schemaIdentity'])
        vault_name = f"kv-{config['resourceStem']}-api"
        self.assertEqual(foundation['l7IngressSecretIdentifier'],
            f'https://{vault_name}.vault.azure.net/secrets/core-l7-ingress-secret')
        self.assertEqual(state, original)

    def test_missing_core_inventory_stops_before_build_or_azure_writes(self):
        config, state = fixture()
        config['publishApis'] = True
        del state['outputs']['managementClientInventory']
        with self.isolated_cli(config, state) as (arguments, observed):
            with self.assertRaisesRegex(ValueError, 'management client inventory is required'):
                gateway.main(arguments)
            observed['application_state'].assert_called_once_with(config, observed['transport'].return_value, 'gateway')
            observed['transport'].return_value.request.assert_not_called()
            for boundary in ('source_bundle', 'run_json', 'build_image', 'deploy_release'):
                observed[boundary].assert_not_called()

    def test_other_or_missing_apim_instance_stops_before_build_or_deployment(self):
        for value in (None, 'def456'):
            config, state = fixture()
            config['publishApis'] = True
            if value is None:
                del state['apimInstanceId']
            else:
                state['apimInstanceId'] = value
            with self.subTest(value=value), self.isolated_cli(config, state) as (arguments, observed):
                with self.assertRaisesRegex(ValueError, 'different APIM instance'):
                    gateway.main(arguments)
                observed['transport'].return_value.request.assert_not_called()
                for boundary in ('application_state', 'source_bundle', 'run_json', 'build_image', 'deploy_release'):
                    observed[boundary].assert_not_called()

    def test_stale_ingress_foundation_stops_before_build_or_azure_writes(self):
        for field,value in (("enabled", False), ("l7IngressEnabled", False), ("publicHostName", "foreign.example.com")):
            config,state=fixture()
            config["publishApis"]=True
            state["outputs"]["ingressSecrets"][field]=value
            with self.subTest(field=field),self.isolated_cli(config,state) as (arguments,observed):
                with self.assertRaisesRegex(ValueError,"Deploy the infrastructure"): gateway.main(arguments)
                observed['application_state'].assert_called_once()
                observed['transport'].return_value.request.assert_not_called()
                for boundary in ("source_bundle","run_json","build_image","deploy_release","publication_plan"):
                    observed[boundary].assert_not_called()

    def test_gateway_publication_uses_core_outputs_and_broker_without_additional_workloads(self):
        config, state = fixture()
        config["publishApis"] = True
        with self.isolated_cli(config, state) as (arguments, observed):
            self.assertEqual(gateway.main(arguments), 0)
            self.assertEqual(observed["run_json"].call_count, 2)
            self.assertEqual(set(observed["deploy_release"].call_args.args[3]), {"gateway", "apis"})
            observed["publication_plan"].assert_called_once_with(config, state)
            identity = observed["deploy_release"].call_args.args[2]["credentialOidcIdentity"]
            self.assertEqual(identity["id"], state["outputs"]["gatewayFoundation"]["credentialOidcIdentity"]["id"])
            observed["verify_oidc_identity"].assert_called_once_with(identity, observed['transport'].return_value)

    def test_execute_uses_current_foundation_and_foundry_even_with_explicit_state_file(self):
        config, state = fixture()
        config['publishApis'] = True
        with self.isolated_cli(config, state) as (arguments, observed), \
                mock.patch.object(gateway, 'read_foundry_receipt') as saved:
            path = Path(arguments[3])
            protected_json(path, {**state, 'outputs': {}})
            current = {'status': 'deployed', 'foundryModels': [], 'skippedFoundryModels': []}
            observed['current_foundry_receipt'].return_value = current
            self.assertEqual(gateway.main(arguments), 0)
            saved.assert_not_called()
            arm = observed['transport'].return_value
            observed['application_state'].assert_called_once_with(config, arm, 'gateway')
            observed['current_foundry_receipt'].assert_called_once_with(config, state, arm)
            self.assertIs(observed['resolve_publication_configuration'].call_args.kwargs['foundry_receipt'], current)
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['outputs'], {})

    def test_plan_with_only_foundry_missing_reads_models_without_replacing_the_foundation(self):
        config, state = fixture()
        config['services']['modelDeployments'] = [{'name': 'synthetic', 'modelName': 'synthetic',
            'modelFormat': 'OpenAI', 'versionUpgradeOption': 'NoAutoUpgrade', 'capacity': 1}]
        with self.isolated_cli(config, state) as (arguments, observed):
            arguments.remove('--execute')
            current = {'status': 'deployed', 'foundryModels': [], 'skippedFoundryModels': [
                {'name': 'synthetic', 'reason': 'model-not-listed'}]}
            observed['current_foundry_receipt'].return_value = current
            self.assertEqual(gateway.main(arguments), 0)
            observed['application_state'].assert_not_called()
            observed['current_foundry_receipt'].assert_called_once_with(config, state, observed['transport'].return_value)
            self.assertIs(observed['resolve_publication_configuration'].call_args.kwargs['foundry_receipt'], current)
            for name in ('deploy_release', 'build_image', 'read_models'):
                observed[name].assert_not_called()

    def test_invalid_receipt_never_triggers_a_live_lookup_in_a_local_plan(self):
        config, state = fixture()
        with self.isolated_cli(config, state) as (arguments, observed):
            arguments.remove('--execute')
            path = Path(arguments[3]).parent / 'foundry-deployment.json'
            protected_json(path, [])
            with self.assertRaisesRegex(ValueError, 'malformed'):
                gateway.main(arguments)
            for name in ('current_foundry_receipt', 'application_state', 'transport', 'protected_json'):
                observed[name].assert_not_called()

    def test_cli_refuses_public_or_other_environment_paths_before_building(self):
        """引数で別環境を指定しても、計画・build・Azure要求へ進めない。"""
        for option, relative in (
            ('--config', 'params/test.local.json'),
            ('--config', '.local/other/params.local.json'),
            ('--state-file', '.local/other/state/latest.json'),
            ('--output', '.local/other/state/gateway-plan.json'),
        ):
            config, state = fixture()
            with self.subTest(option=option, path=relative), self.isolated_cli(config, state) as (arguments, observed):
                arguments[arguments.index(option) + 1] = str(gateway.REPOSITORY / relative)
                with self.assertRaisesRegex(ValueError, r'Runtime (?:files|input/output)'):
                    gateway.main(arguments)
                for name in ('resolve_publication_configuration', 'source_bundle', 'run_json',
                             'build_image', 'deploy_release', 'protected_json', 'transport'):
                    observed[name].assert_not_called()

    def test_new_core_state_has_the_database_without_a_precreated_broker(self):
        config, state = fixture()
        foundation = gateway.foundation_inputs(config, state)
        del state['outputs']['credentialBroker']
        state['outputs']['gatewayFoundation'] = foundation
        self.assertEqual(gateway.foundation_inputs(config, state), foundation)
        self.assertTrue(foundation['databaseId'].endswith('/databases/' + foundation['databaseName']))
        self.assertEqual(gateway.build_state(state, foundation)['outputs']['credentialBroker']['registryName'], foundation['registryName'])
        self.assertNotIn('credentialBroker', state['outputs'])

    def test_foreign_state_cannot_target_another_environment(self):
        config, state = fixture()
        state['subscriptionId'] = 'other'
        with self.assertRaisesRegex(ValueError, 'differs'):
            gateway.foundation_inputs(config, state)

    def test_foundation_requires_complete_core_outputs(self):
        for replacement in (None, {}, {'schemaIdentity': {}}):
            config, state = fixture()
            if replacement is None:
                del state['outputs']['gatewayFoundation']
            else:
                state['outputs']['gatewayFoundation'] = replacement
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                gateway.foundation_inputs(config, state)

    def test_existing_broker_key_is_never_read_or_rotated(self):
        config, state = fixture()
        transport = mock.Mock()
        transport.request.return_value = ok({'properties': {'value': 'not-exposed'}})
        with mock.patch.object(gateway, 'prepare_secret') as generate:
            self.assertEqual(gateway.broker_secret(config, gateway.foundation_inputs(config, state), transport), '')
        generate.assert_not_called()
        self.assertEqual(transport.request.call_args.args[0], 'GET')
        self.assertEqual(transport.request.call_args.args[1], gateway.group_scope(config)
            + '/providers/Microsoft.KeyVault/vaults/kv-' + config['resourceStem']
            + '-api/secrets/core-credential-broker-key?api-version=2023-07-01')

    def test_pii_store_requires_owned_private_account_and_persistent_partition(self):
        from deployment.arm_response import DeploymentError
        from deployment.helpers.pii_foundation import verify_receipt_store
        config, _ = fixture()
        kind = 'Microsoft.DocumentDB/databaseAccounts'
        resource = gateway.group_scope(config) + '/providers/' + kind + '/cosno-' + config['resourceStem'] + '-pii'
        account = {'id': resource, 'type': kind, 'kind': 'GlobalDocumentDB', 'location': config['location'],
                   'tags': {'azd-product': config['productName'], 'azd-env-name': config['environmentName']},
                   'properties': {'provisioningState': 'Succeeded', 'publicNetworkAccess': 'Disabled',
                                  'disableLocalAuth': True, 'capabilities': [{'name': 'EnableServerless'}]}}
        database = f"cosmos-{config['resourceStem']}-masking"
        container = {'id': f'{resource}/sqlDatabases/{database}/containers/receipts',
                     'properties': {'resource': {'id': 'receipts', 'partitionKey': {'kind': 'Hash', 'version': 2, 'paths': ['/pk']}}}}
        for mutation in ('valid', 'foreign', 'public', 'expiry', 'partition', 'unprovisioned'):
            with self.subTest(mutation=mutation):
                current, receipts = copy.deepcopy(account), copy.deepcopy(container)
                if mutation == 'foreign':
                    current['tags'].pop('azd-env-name')
                elif mutation == 'public':
                    current['properties']['publicNetworkAccess'] = 'Enabled'
                elif mutation == 'expiry':
                    receipts['properties']['resource']['defaultTtl'] = 300
                elif mutation == 'partition':
                    receipts['properties']['resource']['partitionKey']['paths'] = ['/thread']
                transport = mock.Mock()
                transport.request.side_effect = ([ok(code=404)] if mutation == 'unprovisioned' else [ok(current), ok(receipts)])
                if mutation == 'valid':
                    verify_receipt_store(config, transport, require_ready=True)
                else:
                    with self.assertRaises(DeploymentError):
                        verify_receipt_store(config, transport, require_ready=True)
    def test_new_broker_key_is_created_only_after_confirmed_absence(self):
        config, state = fixture()
        transport = mock.Mock()
        transport.request.return_value = ok(code=404)
        with mock.patch.object(gateway, 'prepare_secret', return_value={'credentialBrokerKey': 'new'}) as generate:
            self.assertEqual(gateway.broker_secret(config, gateway.foundation_inputs(config, state), transport), 'new')
        generate.assert_called_once()
        transport.request.return_value = ok(code=403)
        with mock.patch.object(gateway, 'prepare_secret') as generate:
            with self.assertRaises(ValueError):
                gateway.broker_secret(config, gateway.foundation_inputs(config, state), transport)
        generate.assert_not_called()

    def test_empty_business_login_still_prepares_key_and_discovers_existing_broker(self):
        config, state = fixture()
        config['gateway']['authentication'].pop('credentialLogin')
        config['credentialProviders'] = []
        writer = mock.Mock()
        with mock.patch.object(credential_broker_lifecycle, 'prepare_credential', return_value='synthetic-key') as prepare:
            self.assertEqual(gateway.prepare_secret(config, ROOT, writer), {'credentialBrokerKey': 'synthetic-key'})
        prepare.assert_called_once_with(config, ROOT, 'credential-broker', writer)
        prefix = (gateway.group_scope(config) + '/providers/Microsoft.App/')
        transport = mock.Mock()
        transport.request.return_value = ok({
            'id': prefix + 'containerApps/' + state['outputs']['credentialBroker']['applicationName'],
            'properties': {'managedEnvironmentId': state['outputs']['gatewayFoundation']['brokerEnvironmentId'],
                           'provisioningState': 'Succeeded'},
        })
        self.assertTrue(credential_broker_lifecycle.discover_existing_application(config, transport))
        self.assertEqual(transport.request.call_args.args[0], 'GET')
        transport.request.return_value = ok(code=404)
        self.assertFalse(credential_broker_lifecycle.discover_existing_application(config, transport))

    def release(self, fail=None):
        config, state = fixture()
        values = {'deployApplication': False, 'imageDigest': DIGEST, 'brokerKey': 'private-key'}
        events = []
        transport = mock.Mock()
        transport.request.side_effect = lambda *args: events.append('schema-start') or ok({'name': 'schema-run'})
        def deploy(config, values, template, transport):
            events.append('app' if values['deployApplication'] else 'database-cm')
            if values['deployApplication']:
                self.assertEqual(values['brokerKey'], '')
            return {'credentialBroker': state['outputs']['credentialBroker']}
        def schema(*args):
            events.append('schema-wait')
            if fail == 'schema':
                raise ValueError('schema failed')
        def ready(*args, expected_catalog):
            self.assertEqual(expected_catalog, RESPONSES_CATALOG)
            events.append('ready')
            if fail == 'ready':
                raise ValueError('not ready')
        def publish(*args):
            events.append('apis')
            return {'status': 'management-plane-published'}
        def callback(*args):
            events.append('callback-waf')
            if fail == 'callback-waf':
                raise ValueError('callback WAF failed')
            return {'path': '/auth/connections/browser/identity-callback', 'policyUpdated': True}
        with mock.patch.object(gateway.api_publication, 'prepare_plan', return_value={}):
            result = deploy_release(config, state, values, {'gateway': {}, 'apis': {}}, transport,
                deploy=deploy, schema_wait=schema, readiness_wait=ready,
                refresh=lambda *args: events.append('named-values'), publish=publish, callback_waf=callback,
                data_waf=lambda *args, **kwargs: events.append('data-waf'),
                client_prepare=lambda *args, **kwargs: None,
                progress=lambda *args, **kwargs: None)
        return result, events

    def test_sql_precedes_application_and_api_publication(self):
        result, events = self.release()
        self.assertEqual(events, ['database-cm', 'schema-start', 'schema-wait', 'app', 'ready', 'named-values', 'apis', 'callback-waf', 'data-waf'])
        self.assertTrue(result['sqlInitialized'])
        self.assertTrue(result['applicationReady'])
        self.assertFalse(result['azdUpExecuted'])
        self.assertFalse(result['runtimeVerified'])
        self.assertEqual(result['callbackWaf']['path'], '/auth/connections/browser/identity-callback')

    def test_callback_failure_is_not_reported_as_successful_deployment(self):
        with self.assertRaisesRegex(ValueError, 'callback WAF failed'):
            self.release('callback-waf')

    def test_failed_sql_or_revision_cannot_publish_apis(self):
        for fail in ('schema', 'ready'):
            with self.subTest(fail=fail), self.assertRaises(ValueError):
                self.release(fail)

    def test_disabled_publication_is_rejected_before_compilation_or_azure(self):
        config, state = fixture()
        config['publishApis'] = False
        with self.isolated_cli(config, state) as (arguments, observed):
            with self.assertRaisesRegex(ValueError, 'publishApis=true'):
                gateway.main(arguments)
            for name in ('run_json', 'verify_existing_provider_registrations', 'transport',
                         'build_image', 'deploy_release', 'protected_json'):
                observed[name].assert_not_called()

    def test_invalid_digest_is_rejected_before_compilation_or_azure(self):
        config, state = fixture()
        config['publishApis'] = True
        with self.isolated_cli(config, state) as (arguments, observed):
            with self.assertRaisesRegex(ValueError, 'immutable sha256'):
                gateway.main(arguments + ['--image-digest', 'latest'])
            observed['run_json'].assert_not_called()
            observed['transport'].assert_not_called()
            observed['deploy_release'].assert_not_called()

    def test_pii_prerequisites_stop_unmasked_publication_before_broker_key_build_or_sql(self):
        config, state = fixture()
        config['publishApis'] = True
        config['apiDefinitions'] = [speech_fixture()]
        for dependency in ('pii_platform', 'pii_routing', 'piiRelayHost'):
            with self.subTest(dependency=dependency), self.isolated_cli(config, state) as (arguments, observed):
                if dependency == 'piiRelayHost':
                    del observed['publication_plan'].return_value['parameters'][dependency]
                else:
                    observed[dependency].side_effect = ValueError('PII relay is unavailable')
                with self.assertRaisesRegex(ValueError, 'PII relay'):
                    gateway.main(arguments)
                for step in ('broker_secret', 'build_image', 'deploy_release'):
                    observed[step].assert_not_called()

    def test_build_failure_does_not_start_database_application_or_api_deployment(self):
        config, state = fixture()
        config['publishApis'] = True
        with self.isolated_cli(config, state) as (arguments, observed):
            observed['build_image'].side_effect = ValueError('image build failed')
            with self.assertRaisesRegex(ValueError, 'image build failed'):
                gateway.main(arguments)
            observed['build_image'].assert_called_once()
            observed['deploy_release'].assert_not_called()

    def test_existing_digest_skips_image_build_and_temporary_push_permission(self):
        config, state = fixture()
        config['publishApis'] = True
        with self.isolated_cli(config, state) as (arguments, observed):
            self.assertEqual(gateway.main(arguments + ['--image-digest', DIGEST]), 0)
            observed['source_bundle'].assert_not_called()
            observed['build_image'].assert_not_called()
            observed['deploy_release'].assert_called_once()
            self.assertEqual(observed['deploy_release'].call_args.args[2]['imageDigest'], DIGEST)
            observed['read_models'].assert_called_once_with(config, state, observed['transport'].return_value,
                                                          allow_empty=False)
            values = observed['deploy_release'].call_args.args[2]
            self.assertEqual(values['responsesCatalog'], RESPONSES_CATALOG)
            self.assertNotIn(RESPONSES_MODELS[0]['name'], json.dumps(values['configuration']))
            self.assertNotIn(RESPONSES_MODELS[0]['name'], sys.stdout.getvalue())

    def test_inventory_failure_stops_before_deploying_the_broker(self):
        config, state = fixture()
        config['publishApis'] = True
        with self.isolated_cli(config, state) as (arguments, observed):
            observed['read_models'].side_effect = ValueError('unavailable inventory')
            for options in ([], ['--allow-empty-responses']):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'unavailable inventory'):
                    gateway.main(arguments + options)
            observed['build_image'].assert_not_called()
            observed['deploy_release'].assert_not_called()

    def test_allow_empty_responses_publishes_an_empty_broker_catalog_only_when_confirmed(self):
        config, state = fixture()
        config['publishApis'] = True
        with self.isolated_cli(config, state) as (arguments, observed):
            arguments += ['--image-digest', DIGEST, '--allow-empty-responses']
            observed['read_models'].return_value = []
            self.assertEqual(gateway.main(arguments), 0)
            observed['read_models'].assert_called_once_with(config, state, observed['transport'].return_value,
                                                          allow_empty=True)
            expected = {'schemaVersion': 1, 'models': []}
            self.assertEqual(json.loads(observed['deploy_release'].call_args.args[2]['responsesCatalog']), expected)
            observed['read_models'].reset_mock()
            workspace = local_paths(config, gateway.REPOSITORY)
            with gateway.lock_environment(workspace):
                self.assertEqual(gateway.main(arguments, _locked_workspace=workspace, _responses=[]), 0)
            observed['read_models'].assert_not_called()
            self.assertEqual(json.loads(observed['deploy_release'].call_args.args[2]['responsesCatalog']), expected)

    def test_release_reuses_only_its_already_held_gateway_environment_lock(self):
        config, state = fixture()
        config['publishApis'] = True
        with self.isolated_cli(config, state) as (arguments, observed):
            workspace = local_paths(config, gateway.REPOSITORY)
            with gateway.lock_environment(workspace):
                with self.assertRaisesRegex(gateway.OperationError, 'Another operation'):
                    gateway.main(arguments)
                with self.assertRaisesRegex(ValueError, 'held release lock does not match'):
                    gateway.main(arguments, _locked_workspace=object())
                self.assertEqual(gateway.main(arguments + ['--image-digest', DIGEST], _locked_workspace=workspace,
                                              _responses=RESPONSES_MODELS), 0)
            observed['read_models'].assert_not_called()
            observed['deploy_release'].assert_called_once()
            self.assertEqual(observed['deploy_release'].call_args.args[2]['responsesCatalog'], RESPONSES_CATALOG)

    def test_generated_source_is_saved_protected_and_excluded_from_cli_summary(self):
        config, state = fixture()
        config['publishApis'] = True
        source = {'schemaVersion': 1, 'fixtureSourceXml': '<fragment>synthetic-private-source</fragment>'}
        result = {'status': 'deployed', 'apiPublication': {'entraPublicationSource': source, 'runtimeVerified': False}}
        with self.isolated_cli(config, state) as (arguments, observed):
            observed['deploy_release'].return_value = result
            self.assertEqual(gateway.main(arguments + ['--image-digest', DIGEST]), 0)
            stored_path, stored = observed['protected_json'].call_args.args
            self.assertEqual(stored_path.name, 'gateway-deployment.json')
            self.assertEqual(stored['apiPublication']['entraPublicationSource'], source)
            self.assertNotIn('synthetic-private-source', sys.stdout.getvalue())
            self.assertNotIn('entraPublicationSource', sys.stdout.getvalue())
            self.assertEqual(result['apiPublication']['entraPublicationSource'], source)

    def test_normal_publication_does_not_read_stale_source_and_records_live_changes_privately(self):
        config, state = fixture()
        config['publishApis'] = True
        with self.isolated_cli(config, state) as (arguments, observed):
            folder = Path(arguments[3]).parent
            checkpoint = folder / 'gateway-api-source.json'
            protected_json(checkpoint, {'schemaVersion': 1})
            checkpoint.write_text('{', encoding='utf-8')
            self.assertEqual(gateway.main(arguments + ['--image-digest', DIGEST]), 0)
            publication_state = observed['publication_plan'].call_args.args[1]
            self.assertNotIn('apiPublicationSourceCheckpoint', publication_state)
            changes = {'create': ['/apis/synthetic-create'], 'update': [], 'delete': ['/apis/synthetic-remove']}
            observed['deploy_release'].call_args.kwargs['on_plan'](changes)
            observed['protected_json'].assert_called_with(folder / 'gateway-api-changes.json', changes)
            self.assertIn('作成 1 件、更新 0 件、撤去 1 件', sys.stdout.getvalue())
            self.assertNotIn('synthetic-remove', sys.stdout.getvalue())

    def test_resume_preserves_recorded_workload_evidence_and_updates_gateway_receipt(self):
        config, state = fixture()
        config['publishApis'] = True
        plan = {'apimId': 'synthetic-apim', 'deploymentId': 'synthetic-publication'}
        workload = {'azdUpExecuted': False, 'sqlInitialized': True, 'applicationReady': True,
                    'imageDigest': DIGEST, 'credentialBroker': {'provisioningState': 'Succeeded'}}
        publication = {'status': 'management-plane-published', 'entraPublicationSource': {'privateSource': True}}
        waf = {'speechWaf': {'prepared': True}}
        with self.isolated_cli(config, state) as (arguments, observed), \
                mock.patch.object(gateway.api_publication, 'execute_plan', return_value=publication) as resume, \
                mock.patch.object(gateway, 'configure_gateway_waf', return_value=waf):
            observed['publication_plan'].return_value = plan
            path = Path(arguments[3]).parent / 'gateway-api-closed-stage.json'
            checkpoint = {'schemaVersion': 1, 'source': 'synthetic'}
            protected_json(path.with_name('gateway-api-source.json'), checkpoint)
            stage = {'scope': {**gateway.publication_scope(config, plan), 'resourceStem': 'synthetic-foreign'},
                     'gatewayDeployment': workload, 'publication': {'schemaVersion': 1}}
            protected_json(path, stage)
            with self.assertRaisesRegex(ValueError, 'does not match the selected publication'):
                gateway.main(arguments + ['--resume-closed-stage'])
            observed['transport'].assert_not_called()
            resume.assert_not_called()
            stage['scope'] = gateway.publication_scope(config, plan)
            protected_json(path, stage)
            self.assertEqual(gateway.main(arguments + ['--resume-closed-stage']), 0)
            observed['application_state'].assert_not_called()
            observed['current_foundry_receipt'].assert_not_called()
            self.assertEqual(observed['publication_plan'].call_args.kwargs, {'resume': True})
            self.assertEqual(observed['publication_plan'].call_args.args[1]['apiPublicationSourceCheckpoint'], checkpoint)
            self.assertEqual(resume.call_args.kwargs['stage_record'], stage['publication'])
            saved_path, saved = observed['protected_json'].call_args.args
            self.assertEqual(saved_path.name, 'gateway-deployment.json')
            self.assertEqual(saved, {**workload, **waf, 'status': 'deployed', 'publicationResumed': True,
                'apiPublication': publication, 'runtimeVerified': False})
            observed['deploy_release'].assert_not_called()
            observed['build_image'].assert_not_called()
            self.assertNotIn('entraPublicationSource', sys.stdout.getvalue())

    def test_empty_business_profiles_still_initialize_broker_before_publication(self):
        config, state = fixture()
        config['gateway']['authentication'].pop('credentialLogin')
        config['credentialProviders'] = []
        events = []
        transport = mock.Mock()
        transport.request.side_effect = lambda *args: events.append('schema-start') or ok({'name': 'schema-run'})
        schema_wait = mock.Mock(side_effect=lambda *args: events.append('schema-wait'))
        readiness_wait = mock.Mock(side_effect=lambda *args, **kwargs: events.append('ready'))
        callback_waf = mock.Mock()
        values = {'deployApplication': False, 'imageDigest': DIGEST, 'brokerKey': 'synthetic-initial-key'}
        def settings(*args):
            events.append('app' if values['deployApplication'] else 'database')
            if values['deployApplication']:
                self.assertEqual(values['brokerKey'], '')
            return {'credentialBroker': state['outputs']['credentialBroker']}
        with mock.patch.object(gateway.api_publication, 'prepare_plan', return_value={}):
            result = deploy_release(config, state, values, {'gateway': {}, 'apis': {}}, transport,
                deploy=settings, schema_wait=schema_wait, readiness_wait=readiness_wait,
                refresh=lambda *args: events.append('named-values'),
                publish=lambda *args: events.append('apis') or {'status': 'management-plane-published'},
                callback_waf=callback_waf, data_waf=lambda *args, **kwargs: events.append('data-waf'),
                client_prepare=lambda *args, **kwargs: events.append('maintenance'),
                progress=lambda *args, **kwargs: None)
        self.assertEqual(events, ['database', 'maintenance', 'schema-start', 'schema-wait',
                                 'app', 'maintenance', 'ready', 'named-values', 'apis', 'data-waf'])
        schema_wait.assert_called_once_with(config, 'schema-run', transport)
        readiness_wait.assert_called_once_with(config, transport, expected_catalog=RESPONSES_CATALOG)
        callback_waf.assert_not_called()
        self.assertEqual(transport.request.call_args.args[0], 'POST')
        self.assertTrue(result['sqlInitialized'])
        self.assertTrue(result['applicationReady'])
        self.assertNotIn('credentialLogin', config['gateway']['authentication'])

    def test_default_plan_is_offline_and_does_not_edit_parameters(self):
        config, state = fixture()
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder).resolve()
            workspace = local_paths(config, folder)
            workspace.ensure()
            params, state_file, output = workspace.params, workspace.state / 'latest.json', workspace.state / 'gateway-plan.json'
            params.write_text('original-user-input')
            state_file.write_text(json.dumps(state))
            with mock.patch.object(gateway, 'REPOSITORY', folder), \
                    mock.patch.dict(os.environ, {'AZURE_ENV_NAME': config['environmentName'], 'PYTHONDONTWRITEBYTECODE': '1'}, clear=True), \
                    mock.patch.object(gateway, 'load_configuration_source', return_value={**config, 'apiDefinitions': []}), \
                    mock.patch('deployment.helpers.configuration.normalize_configuration', return_value=config), \
                    mock.patch.object(gateway, 'resolve_publication_configuration', return_value=config), \
                    mock.patch.object(gateway.api_publication, 'prepare_plan', return_value={}), \
                    mock.patch.object(gateway, 'source_bundle', return_value=(b'public', 'hash')), \
                    mock.patch.object(gateway, 'reusable_image', return_value=None), \
                    mock.patch.object(gateway, 'verify_existing_provider_registrations') as providers, \
                    mock.patch.object(gateway, 'run_json') as runner, \
                    mock.patch.object(gateway, 'ArmTransport') as transport, \
                    mock.patch.object(gateway.responses_catalog, 'read_models') as read_models, \
                    mock.patch('sys.stdout', new=io.StringIO()):
                arguments = ['--config', str(params), '--state-file', str(state_file), '--output', str(output)]
                for options in ([], ['--allow-empty-responses']):
                    self.assertEqual(gateway.main(arguments + options), 0)
            providers.assert_not_called()
            runner.assert_not_called()
            transport.assert_not_called()
            self.assertEqual(params.read_text(), 'original-user-input')
            plan = json.loads(output.read_text(encoding='utf-8'))
            read_models.assert_not_called()
            self.assertTrue(plan['responsesCatalogPending'])
            self.assertEqual(plan['azureWrites'], 0)
            self.assertFalse(plan['azdUpRequired'])
            self.assertEqual(plan['parameters']['brokerCpu'], '0.5')
            self.assertNotIn('brokerKey', plan['parameters'])

    def test_gateway_reads_selected_foundry_receipt_with_named_foundation_deployment(self):
        config, state = fixture()
        with self.isolated_cli(config, state) as (arguments, observed):
            workspace = local_paths(config, gateway.REPOSITORY)
            receipt = {'status': 'deployed', 'foundryModels': [], 'skippedFoundryModels': []}
            protected_json(workspace.state / 'foundry-deployment.json', receipt)
            observed['run_json'].return_value = {'properties': {'provisioningState': 'Succeeded', 'outputs': {}}}
            arguments.remove('--execute')
            arguments.extend(('--deployment-name', 'synthetic-foundation'))
            with mock.patch('deployment.helpers.configuration.load_configuration', return_value=config), \
                 mock.patch.object(gateway, 'state_from_outputs', return_value=state):
                self.assertEqual(gateway.main(arguments), 0)
            self.assertEqual(observed['resolve_publication_configuration'].call_args.kwargs['foundry_receipt'], receipt)
            observed['application_state'].assert_not_called()
            observed['current_foundry_receipt'].assert_not_called()
            observed['transport'].assert_not_called()

    def test_speech_waf_follows_api_publication_without_business_login(self):
        config, state = fixture()
        config['gateway']['authentication'].pop('credentialLogin')
        config['apiDefinitions'].append(speech_fixture())
        events = []
        speech = mock.Mock(side_effect=lambda *args: events.append('speech-waf') or {'paths': ['/speech']})
        transport = mock.Mock()
        transport.request.return_value = ok({'name': 'schema-run'})
        with mock.patch.object(gateway.api_publication, 'prepare_plan', return_value={}):
            result = deploy_release(config, state, {'imageDigest': DIGEST, 'deployApplication': False}, {'gateway': {}, 'apis': {}}, transport,
                deploy=lambda *args: {}, refresh=lambda *args: None,
                publish=lambda *args: events.append('apis') or {}, speech_waf=speech,
                schema_wait=lambda *args: None, readiness_wait=lambda *args, **kwargs: None,
                client_prepare=lambda *args, **kwargs: None, data_waf=lambda *args, **kwargs: None,
                progress=lambda *args, **kwargs: None)
        self.assertEqual(events, ['apis', 'speech-waf'])
        self.assertEqual(result['speechWaf'], {'paths': ['/speech']})
        speech.assert_called_once()

    def test_speech_waf_failure_is_not_reported_as_successful_deployment(self):
        config, state = fixture()
        config['gateway']['authentication'].pop('credentialLogin')
        config['apiDefinitions'].append(speech_fixture())
        transport = mock.Mock()
        transport.request.return_value = ok({'name': 'schema-run'})
        with mock.patch.object(gateway.api_publication, 'prepare_plan', return_value={}):
            with self.assertRaisesRegex(ValueError, 'speech WAF failed'):
                deploy_release(config, state, {'imageDigest': DIGEST, 'deployApplication': False}, {'gateway': {}, 'apis': {}}, transport,
                    deploy=lambda *args: {}, refresh=lambda *args: None, publish=lambda *args: {},
                    speech_waf=mock.Mock(side_effect=ValueError('speech WAF failed')),
                    schema_wait=lambda *args: None, readiness_wait=lambda *args, **kwargs: None,
                    client_prepare=lambda *args, **kwargs: None,
                    progress=lambda *args, **kwargs: None)

    def test_offline_plan_includes_the_speech_waf_step_for_reconstruction(self):
        config, state = fixture()
        config['apiDefinitions'].append(speech_fixture())
        with self.isolated_cli(config, state) as (arguments, observed):
            arguments.remove('--execute')
            self.assertEqual(gateway.main(arguments), 0)
            plan = observed['protected_json'].call_args.args[1]
            self.assertIn('configure-gateway-speech-waf', plan['steps'])
            self.assertEqual(plan['azureWrites'], 0)
            observed['transport'].assert_not_called()
            observed['deploy_release'].assert_not_called()

    def test_document_waf_follows_publication_and_is_required_for_success(self):
        config,state=fixture()
        config['gateway']['authentication'].pop('credentialLogin')
        config['apiDefinitions'].append(json.loads((ROOT/'apps/api-gateway/apis/document-analysis-v1.json').read_text(encoding='utf-8')))
        events=[]
        document=mock.Mock(side_effect=lambda *args: events.append('document-waf') or {'paths':['/tools/documents/v1/analyze']})
        transport = mock.Mock()
        transport.request.return_value = ok({'name': 'schema-run'})
        with mock.patch.object(gateway.api_publication,'prepare_plan',return_value={}):
            result=deploy_release(config,state,{'imageDigest':DIGEST,'deployApplication':False},{'gateway':{},'apis':{}},transport,
                deploy=lambda *args:{},refresh=lambda *args:None,publish=lambda *args:events.append('apis') or {},document_waf=document,
                schema_wait=lambda *args:None,readiness_wait=lambda *args,**kwargs:None,client_prepare=lambda *args,**kwargs:None,
                data_waf=lambda *args,**kwargs:events.append('data-waf') or {},progress=lambda *args,**kwargs:None)
        self.assertEqual(events,['apis','document-waf','data-waf'])
        self.assertEqual(result['documentWaf']['paths'],['/tools/documents/v1/analyze'])
        with mock.patch.object(gateway.api_publication,'prepare_plan',return_value={}):
            with self.assertRaisesRegex(ValueError,'document WAF failed'):
                deploy_release(config,state,{'imageDigest':DIGEST,'deployApplication':False},{'gateway':{},'apis':{}},transport,
                    deploy=lambda *args:{},refresh=lambda *args:None,publish=lambda *args:{},
                    document_waf=mock.Mock(side_effect=ValueError('document WAF failed')),
                    schema_wait=lambda *args:None,readiness_wait=lambda *args,**kwargs:None,client_prepare=lambda *args,**kwargs:None,
                    progress=lambda *args,**kwargs:None)

    def test_offline_plan_includes_document_waf_without_writing_azure(self):
        config,state=fixture()
        config['apiDefinitions'].append(json.loads((ROOT/'apps/api-gateway/apis/document-analysis-v1.json').read_text(encoding='utf-8')))
        with self.isolated_cli(config,state) as (arguments,observed):
            arguments.remove('--execute')
            self.assertEqual(gateway.main(arguments),0)
            plan=observed['protected_json'].call_args.args[1]
            self.assertIn('configure-gateway-document-waf',plan['steps'])
            self.assertEqual(plan['azureWrites'],0)
            observed['transport'].assert_not_called()


if __name__ == '__main__':
    unittest.main()
