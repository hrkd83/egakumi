"""Portal配備の環境境界と、SQL初期化を先行する更新順序を確認する。"""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import UUID
from tests import REPOSITORY

ROOT = REPOSITORY
from deployment import deploy_portal as portal
from deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_KEYS, foundry_account_ids
from deployment.helpers.paths import local_paths
from tests.support.management_fixtures import client_core_outputs
from tests.support.bicep_helpers import compile_bicep, template_resources


RESPONSES_MODELS = [{'name': 'synthetic-deployment', 'model': 'synthetic-base', 'version': '1'}]


def fixture():
    tenant_id = '22222222-2222-4222-8222-222222222222'
    config = {
        'subscriptionId': '11111111-1111-4111-8111-111111111111',
        'tenantId': tenant_id,
        'resourceStem': 'test-sample', 'location': 'japaneast',
        'documentIntelligenceLocation': 'eastus2',
        'foundryLocations': dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, 'eastus2'),
        'services': {'apimInstanceId': 'abc123'},
        'resourceGroupNames': {'svc': 'rg-test-sample-svc', 'id': 'rg-test-sample-id', 'nw': 'rg-test-sample-nw',
                               'maint': 'rg-test-sample-maint', 'monitor': 'rg-test-sample-monitor'},
        'network': {'subnetPrefixes': {'portal': '192.0.2.0/26', 'apim': '192.0.2.64/26'}},
        'tags': {}, 'productName': 'sample', 'environmentName': 'test',
        'portalAuthentication': {},
        'sqlAdministration': {'entraDbaGroupId': str(UUID(int=67, version=4)), 'entraDbaGroupName': 'Synthetic DBA Group'},
        'credentialProviders': [{'name': 'graph-delegated', 'clientId': '33333333-3333-4333-8333-333333333333',
                                   'oauthTenantId': tenant_id}],
        'portal': {'publicHostName': 'portal.example.com', 'apiAuthentication': {'enabled': True}, 'authentication': {
             'clientId': '33333333-3333-4333-8333-333333333333'}},
        'gateway': {'publicHostName': 'gateway.example.com', 'authentication': {'entra': {
            'audience': '55555555-5555-4555-8555-555555555555', 'requiredScope': 'Gateway.Invoke'}}},
        'apiDefinitions': [],
    }
    identities = '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/rg-test-sample-id/providers/Microsoft.ManagedIdentity/userAssignedIdentities/'
    sql_server_id = portal.group_scope(config) + '/providers/Microsoft.Sql/servers/sql-test-sample'
    state = {key: config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem')}
    state['serviceLocations'] = config['foundryLocations'].copy()
    state['apimInstanceId'] = 'abc123'
    state['outputs'] = {
        **client_core_outputs(config),
        'names': {'apim': 'apim-test-sample-abc123'},
        'gateway': {'publicUrl': 'https://gateway.example.com'},
        'portal': {'applicationName': 'ca-test-sample-portal', 'environmentName': 'cae-test-sample',
            'registryName': 'crtestsampleapp', 'pullIdentityId': identities + 'id-test-sample-portal-pull',
            'runtimeIdentity': {'id': identities + 'id-test-sample-portal-pull', 'name': 'id-test-sample-portal-pull',
                                'clientId': str(UUID(int=61, version=4)), 'principalId': str(UUID(int=62, version=4))},
            'schemaIdentity': {'id': identities + 'id-test-sample-portal-schema', 'name': 'id-test-sample-portal-schema',
                               'clientId': str(UUID(int=63, version=4)), 'principalId': str(UUID(int=64, version=4))},
            'authIdentity': {'id': identities + 'id-test-sample-portal-auth',
                             'clientId': '44444444-4444-4444-8444-444444444444',
                             'principalId': str(UUID(int=66, version=4))},
            'apiAuthIdentity': {'id': identities + 'id-test-sample-portal-api-auth'},
            'sharedSqlServer': 'sql-test-sample.database.windows.net',
            'sharedSqlServerId': sql_server_id,
            'databaseName': 'sqldb-test-sample-portal', 'databaseId': sql_server_id + '/databases/sqldb-test-sample-portal',
            'applicationId': portal.group_scope(config) + '/providers/Microsoft.App/containerApps/ca-test-sample-portal'},
    }
    return config, state


class PortalDeploymentTests(unittest.TestCase):
    def setUp(self):
        # Native ACL behavior is checked by the dedicated Serial integration
        # suite. This offline CLI fixture clears environment/subprocess state.
        if os.name == 'nt':
            acl = mock.patch('deployment.helpers.private_permissions._windows_owner_acl')
            acl.start()
            self.addCleanup(acl.stop)

    def test_cli_refuses_public_or_other_environment_inputs_before_building(self):
        """同名ファイルを探したり、別環境の入力からbuildを始めたりしない。"""
        config, state = fixture()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = local_paths(config, root)
            workspace.ensure()
            workspace.params.write_text('unchanged-input')
            state_file = workspace.state / 'latest.json'
            state_file.write_text(json.dumps(state))
            before = {path: path.read_bytes() for path in (workspace.params, state_file)}
            for option, relative in (
                ('--config', 'params/test.local.json'),
                ('--config', '.local/other/params.local.json'),
                ('--state-file', '.local/other/state/latest.json'),
            ):
                with self.subTest(option=option, path=relative), \
                     mock.patch.object(portal, 'REPOSITORY', root), \
                     mock.patch.dict(os.environ, {'AZURE_ENV_NAME': config['environmentName'], 'PYTHONDONTWRITEBYTECODE': '1'}, clear=True), \
                     mock.patch.object(portal, 'load_configuration', return_value=config), \
                     mock.patch.object(portal, 'source_bundle') as bundle, \
                     mock.patch.object(portal, 'run_json') as cli, \
                     mock.patch.object(portal, 'ArmTransport') as transport, \
                     mock.patch.object(portal, 'protected_json') as write:
                    arguments = ['--config', str(workspace.params), '--state-file', str(state_file), '--execute']
                    arguments[arguments.index(option) + 1] = str(root / relative)
                    with self.assertRaisesRegex(ValueError, r'Runtime (?:files|input/output)'):
                        portal.main(arguments)
                    for boundary in (bundle, cli, transport, write):
                        boundary.assert_not_called()
                self.assertEqual({path: path.read_bytes() for path in before}, before)

    @contextlib.contextmanager
    def isolated_cli(self, *, saved_state=True):
        config, state = fixture()
        readiness = {"protocol": "Https", "port": 443, "portalProbe": "/api/health"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = local_paths(config, root)
            workspace.ensure()
            state_file = workspace.state / "latest.json"
            if saved_state:
                portal.protected_json(state_file, state)
            with mock.patch.object(portal, "REPOSITORY", root), \
                 mock.patch.dict(os.environ, {"AZURE_ENV_NAME": config["environmentName"]}, clear=True), \
                 mock.patch.object(portal, "load_configuration", return_value=config), \
                 mock.patch("deployment.helpers.current_foundation.application_state", return_value=state) as current, \
                 mock.patch.object(portal, "ArmTransport") as transport, \
                 mock.patch.object(portal.responses_catalog, "read_models", return_value=RESPONSES_MODELS) as read_models, \
                 mock.patch.object(portal, "require_appgw_backend_tls_ready") as verify_tls, \
                 mock.patch.object(portal, "run_json", return_value={}), \
                 mock.patch.object(portal, "verify_foundation"), \
                 mock.patch.object(portal, "signing_secret"), \
                 mock.patch("deployment.helpers.portal_api_auth.ensure_initial_key", return_value="synthetic-key-ref"), \
                 mock.patch.object(portal, "deploy_release", return_value={
                     "backendTls": readiness, "callbackWaf": {}, "dataWaf": {}}) as deploy, \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                args = ["--config", str(workspace.params), "--state-file", str(state_file),
                        "--image-digest", "sha256:" + "a" * 64, "--execute"]
                yield SimpleNamespace(config=config, state=state, workspace=workspace, args=args, current=current,
                                      transport=transport.return_value, deploy=deploy, output=output,
                                      read_models=read_models, verify_tls=verify_tls, readiness=readiness)

    def test_execute_uses_current_foundation_and_foundry_even_with_explicit_state_file(self):
        with self.isolated_cli() as cli, \
                mock.patch.object(portal, "read_foundry_receipt") as saved, \
                mock.patch.object(portal, "current_foundry_receipt", return_value=None) as inventory:
            path = cli.workspace.state / "latest.json"
            portal.protected_json(path, {**cli.state, "outputs": {}})
            self.assertEqual(portal.main(cli.args), 0)
            saved.assert_not_called()
            cli.current.assert_called_once_with(cli.config, cli.transport, "portal")
            inventory.assert_called_once_with(cli.config, cli.state, cli.transport)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["outputs"], {})

    def test_plan_reads_only_the_missing_foundry_inventory(self):
        with self.isolated_cli() as cli:
            cli.args.remove("--execute")
            cli.config["capacityProfile"] = "dev"
            cli.config["services"]["modelDeployments"] = [{
                "name": "synthetic", "modelName": "synthetic", "capacity": 1,
                "modelFormat": "OpenAI", "versionUpgradeOption": "NoAutoUpgrade"}]
            cli.state.update(capacityProfile="dev", serviceResourceIds=foundry_account_ids(cli.config))
            portal.protected_json(cli.workspace.state / "latest.json", cli.state)
            receipt = {key: cli.config[key] for key in (
                "subscriptionId", "tenantId", "resourceStem", "capacityProfile", "foundryLocations")}
            receipt.update(status="deployed", serviceResourceIds=cli.state["serviceResourceIds"], foundryModels=[],
                           skippedFoundryModels=[{"name": "synthetic", "reason": "model-not-listed"}])
            with mock.patch.object(portal, "current_foundry_receipt", return_value=receipt) as inventory:
                self.assertEqual(portal.main(cli.args), 0)
                inventory.assert_called_once_with(cli.config, cli.state, cli.transport)
            for boundary in (cli.current, cli.read_models, cli.verify_tls, cli.deploy):
                boundary.assert_not_called()
            self.assertFalse((cli.workspace.state / "foundry-deployment.json").exists())

    def test_plan_without_foundation_defers_runtime_checks_and_writes(self):
        with self.isolated_cli(saved_state=False) as cli:
            cli.args.remove("--execute")
            self.assertEqual(portal.main(cli.args), 0)
            cli.current.assert_called_once_with(cli.config, cli.transport, "portal")
            for boundary in (cli.read_models, cli.verify_tls, cli.deploy):
                boundary.assert_not_called()
            self.assertFalse((cli.workspace.state / "latest.json").exists())

    def test_cli_records_verified_tls_after_portal_release(self):
        with self.isolated_cli() as cli:
            self.assertEqual(portal.main(cli.args), 0)
            cli.verify_tls.assert_called_once()
            cli.read_models.assert_called_once_with(cli.config, cli.state, cli.transport, allow_empty=False)
            availability = json.loads(cli.deploy.call_args.args[1]["modelAvailability"])
            self.assertEqual(availability["responses"], RESPONSES_MODELS)
            self.assertEqual(availability["apis"]["openai-inference-v1"]["responses-create"], ["synthetic-deployment"])
            self.assertEqual(availability["apis"]["azure-speech-v1"], {"tts": [], "stt": []})
            self.assertNotIn("synthetic-deployment", cli.output.getvalue())
            receipt = json.loads((cli.workspace.state / "portal-deployment.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["backendTls"], cli.readiness)
            self.assertTrue(receipt["publicHealthVerified"])

    def test_locked_portal_uses_the_shared_inventory_even_when_intentionally_empty(self):
        for shared in (RESPONSES_MODELS, []):
            with self.subTest(shared=bool(shared)), self.isolated_cli() as cli, portal.lock_environment(cli.workspace):
                options = [] if shared else ["--allow-empty-responses"]
                self.assertEqual(portal.main(cli.args + options, _locked_workspace=cli.workspace, _responses=shared), 0)
                cli.read_models.assert_not_called()
                availability = json.loads(cli.deploy.call_args.args[1]["modelAvailability"])
                self.assertEqual(availability["responses"], shared)
                self.assertEqual(availability["apis"]["openai-inference-v1"]["responses-create"],
                                 [row["name"] for row in shared])

    def test_allow_empty_responses_keeps_the_other_portal_operations(self):
        with self.isolated_cli() as cli:
            cli.read_models.return_value = []
            self.assertEqual(portal.main(cli.args + ["--allow-empty-responses"]), 0)
            cli.read_models.assert_called_once_with(cli.config, cli.state, cli.transport, allow_empty=True)
            availability = json.loads(cli.deploy.call_args.args[1]["modelAvailability"])
            self.assertEqual(availability["responses"], [])
            self.assertEqual(availability["apis"]["openai-inference-v1"]["responses-create"], [])
            self.assertEqual(availability["apis"]["azure-speech-v1"], {"tts": [], "stt": []})

    def test_inventory_read_failure_always_stops_before_portal_deployment(self):
        with self.isolated_cli() as cli:
            cli.read_models.side_effect = ValueError("unavailable inventory")
            for options in ([], ["--allow-empty-responses"]):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "unavailable inventory"):
                    portal.main(cli.args + options)
            cli.deploy.assert_not_called()

    def test_existing_core_output_is_usable_without_redeploying_core(self):
        config, state = fixture()
        original = copy.deepcopy(state)
        values = portal.deployment_inputs(config, state)
        self.assertEqual(values['sqlServer'], 'sql-test-sample.database.windows.net')
        self.assertEqual(values['publicOrigin'], 'https://portal.example.com')
        self.assertEqual(values['gatewayOrigin'], 'https://gateway.example.com')
        self.assertEqual(values['gatewayKeyHeader'], 'api-key')
        config['gateway']['authentication']['subscriptionKeyHeader'] = 'x-fixture-key'
        self.assertEqual(portal.deployment_inputs(config, state)['gatewayKeyHeader'], 'x-fixture-key')
        self.assertEqual(values['networkResourceGroup'], 'rg-test-sample-nw')
        self.assertEqual(values['portalPrefix'], config['network']['subnetPrefixes']['portal'])
        self.assertFalse(values['deployApplication'])
        self.assertEqual(values['tenantId'], config['tenantId'])
        self.assertEqual(values['authIdentity'], original['outputs']['portal']['authIdentity'])
        self.assertEqual(state, original)

    def test_portal_deployment_uses_the_resolved_foundry_inventory(self):
        config, state = fixture()
        candidates = json.loads((ROOT / 'apps/foundry/models.json').read_text(encoding='utf-8'))
        models = candidates['common']['services']['modelDeployments']
        text = next(model for model in models if model['name'] == 'gpt-6.1-sol')
        realtime = next(model for model in models if model['name'] == 'gpt-realtime-2.1-mini')
        config['services']['modelDeployments'] = [{**model, 'capacity': 1} for model in (text, realtime)]
        state['foundryModels'] = [{**realtime, 'modelVersion': '1', 'skuName': 'Standard', 'capacity': 1,
                                  'quotaUsageName': 'Standard.Test'}]
        state['skippedFoundryModels'] = [{'name': text['name'], 'reason': 'configured-sku-not-listed'}]

        manifest = json.loads(portal.deployment_inputs(config, state)['modelAvailability'])
        self.assertEqual(manifest, {'schemaVersion': 1, 'apis': {
            'openai-inference-v1': {'responses-create': [], 'codex-models': []},
            'azure-speech-v1': {'tts': [], 'stt': []},
            'azure-voice-live-webrtc-v1': {'invoke': ['gpt-6.1-sol']},
            'azure-voice-live-ws-v1': {'invoke': ['gpt-6.1-sol']},
            'openai-realtime-ws-v1': {'invoke': ['gpt-realtime-2.1-mini']},
        }})
        config['capacityProfile'] = 'dev'
        accounts = foundry_account_ids(config)
        state.update(capacityProfile='dev', serviceResourceIds=accounts)
        receipt = {key: config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem', 'capacityProfile', 'foundryLocations')}
        receipt.update(status='deployed', serviceResourceIds=accounts, foundryModels=[], skippedFoundryModels=[
            *state['skippedFoundryModels'], {'name': realtime['name'], 'reason': 'no-ga-version'},
        ])
        manifest['apis'].pop('openai-realtime-ws-v1')
        values = portal.deployment_inputs(config, state, foundry_receipt=receipt)
        self.assertEqual(json.loads(values['modelAvailability']), manifest)
        self.assertIn('openai-realtime-ws-v1', json.loads(portal.deployment_inputs(config, state)['modelAvailability'])['apis'])

    def test_portal_firewall_source_must_match_the_live_environment_and_subnet(self):
        for mismatch in (None, 'cae-subnet', 'cidr', 'subnet-id'):
            with self.subTest(mismatch=mismatch):
                config, state = fixture()
                config['portal']['apiAuthentication']['enabled'] = False
                values = portal.deployment_inputs(config, state)
                environment_id = (portal.group_scope(config) + '/providers/Microsoft.App/managedEnvironments/'
                                  + values['environmentName'])
                subnet_id = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/rg-test-sample-nw"
                             '/providers/Microsoft.Network/virtualNetworks/vnet-test-sample/subnets/PortalSubnet')
                subnet = {'id': subnet_id.upper(), 'properties': {'addressPrefix': values['portalPrefix']}}
                environment = {'id': environment_id.upper(), 'properties': {'provisioningState': 'Succeeded',
                    'vnetConfiguration': {'internal': True, 'infrastructureSubnetId': subnet_id.upper()}}}
                if mismatch == 'cae-subnet':
                    environment['properties']['vnetConfiguration']['infrastructureSubnetId'] = subnet_id + '-other'
                elif mismatch == 'cidr':
                    subnet['properties'] = {'addressPrefixes': [config['network']['subnetPrefixes']['apim']]}
                elif mismatch == 'subnet-id':
                    subnet['id'] += '-other'
                identities = {values[key]['id'] for key in ('runtimeIdentity', 'schemaIdentity', 'authIdentity')}
                sql_id = portal.group_scope(config) + '/providers/Microsoft.Sql/servers/sql-test-sample'
                database_id = values['databaseResourceId']
                inventory = {environment_id: environment, subnet_id: subnet,
                    database_id: {'id': database_id, 'properties': {'status': 'Online'}},
                    sql_id: {'id': sql_id, 'properties': {'fullyQualifiedDomainName': values['sqlServer'],
                        'publicNetworkAccess': 'Disabled', 'administrators': {'principalType': 'Group',
                        'sid': config['sqlAdministration']['entraDbaGroupId'], 'tenantId': config['tenantId'],
                        'azureADOnlyAuthentication': True}}}}

                def request(method, url, body):
                    self.assertEqual(method, 'GET')
                    self.assertIsNone(body)
                    resource_id = url.split('?', 1)[0]
                    if resource_id == sql_id:
                        self.assertEqual(url, sql_id + '?$expand=administrators/activedirectory&api-version=2023-08-01')
                    if resource_id in identities:
                        registration = next(values[key] for key in ('runtimeIdentity', 'schemaIdentity', 'authIdentity')
                                            if values[key]['id'] == resource_id)
                        resource = {'id': resource_id, 'name': resource_id.rsplit('/', 1)[1],
                                    'properties': {'tenantId': config['tenantId'],
                                                   'clientId': registration['clientId'],
                                                   'principalId': registration['principalId']}}
                    else:
                        resource = inventory[resource_id]
                    return {'statusCode': 200, 'body': resource}

                transport = mock.Mock()
                transport.request.side_effect = request
                if mismatch is None:
                    portal.verify_foundation(config, values, transport)
                    subnet['properties'] = {'addressPrefixes': [values['portalPrefix']]}
                    portal.verify_foundation(config, values, transport)
                else:
                    with self.assertRaisesRegex(ValueError, 'Portal subnet'):
                        portal.verify_foundation(config, values, transport)

    def test_app_preparation_requires_core_maintenance_inventory(self):
        config, state = fixture()
        del state['outputs']['managementClientInventory']
        with self.assertRaisesRegex(ValueError, 'management client inventory is required'):
            portal.deployment_inputs(config, state)

    def test_portal_rejects_missing_or_mismatched_apim_identity(self):
        for change in ('missing-id', 'other-id', 'other-name'):
            with self.subTest(change=change):
                config, state = fixture()
                if change == 'missing-id':
                    del state['apimInstanceId']
                elif change == 'other-id':
                    state['apimInstanceId'] = 'def456'
                else:
                    state['outputs']['names']['apim'] = 'apim-test-sample-def456'
                with self.assertRaisesRegex(ValueError, 'state differs|APIM name differs'):
                    portal.deployment_inputs(config, state)

    def test_gateway_origin_uses_the_selected_public_domain_without_a_shared_key(self):
        for host in ('gateway.test.example.com', 'gateway.production.example.com'):
            with self.subTest(host=host):
                config, state = fixture()
                config['gateway']['publicHostName'] = host
                state['outputs']['gateway']['publicUrl'] = 'https://' + host
                values = portal.deployment_inputs(config, state)
                self.assertEqual(values['gatewayOrigin'], 'https://' + host)
                self.assertFalse(any('subscription_key' in key.lower() for key in values))

    def test_missing_or_invalid_gateway_output_is_not_filled_from_configuration_or_aliases(self):
        for change in ('missing-gateway', 'missing-url', 'null-gateway', 'list-gateway',
                       'null-url', 'number-url', 'object-url', 'empty-url'):
            with self.subTest(change=change):
                config, state = fixture()
                expected = state['outputs']['gateway']['publicUrl']
                state['outputs']['endpoints'] = {'public': expected}
                state['outputs']['portal']['gatewayOrigin'] = expected
                if change == 'missing-gateway':
                    del state['outputs']['gateway']
                elif change == 'missing-url':
                    del state['outputs']['gateway']['publicUrl']
                elif change in ('null-gateway', 'list-gateway'):
                    state['outputs']['gateway'] = None if change == 'null-gateway' else []
                else:
                    state['outputs']['gateway']['publicUrl'] = {
                        'null-url': None, 'number-url': 443, 'object-url': {'url': expected},
                        'empty-url': '',
                    }[change]
                original = copy.deepcopy((config, state))
                with self.assertRaisesRegex(ValueError, '^The current Gateway public URL output is required$'):
                    portal.deployment_inputs(config, state)
                self.assertEqual((config, state), original)

    def test_gateway_url_mismatch_or_non_origin_value_stops_without_exposing_or_changing_inputs(self):
        invalid_urls = (
            'https://another.example.com', 'http://gateway.example.com',
            'https://gateway.example.com:443', 'https://gateway.example.com:8443',
            'https://operator@gateway.example.com', 'https://gateway.example.com/',
            'https://gateway.example.com/path', 'https://gateway.example.com?query=value',
            'https://gateway.example.com#fragment', ' https://gateway.example.com',
            'https://gateway.example.com\n', 'https://gateway.example.com\t',
            'not-an-origin',
        )
        for url in invalid_urls:
            with self.subTest(url=url):
                config, state = fixture()
                state['outputs']['gateway']['publicUrl'] = url
                original = copy.deepcopy((config, state))
                with self.assertRaises(ValueError) as rejected:
                    portal.deployment_inputs(config, state)
                self.assertEqual(str(rejected.exception),
                                 'The provisioned Gateway public URL differs from the selected configuration')
                self.assertNotIn(url, str(rejected.exception))
                self.assertNotIn(config['gateway']['publicHostName'], str(rejected.exception))
                self.assertEqual((config, state), original)

    def test_configuration_only_gateway_change_requires_matching_core_output(self):
        config, state = fixture()
        config['gateway']['publicHostName'] = 'new-gateway.example.com'
        original = copy.deepcopy((config, state))
        with self.assertRaisesRegex(ValueError, '^The provisioned Gateway public URL differs from the selected configuration$'):
            portal.deployment_inputs(config, state)
        self.assertEqual((config, state), original)

    def test_cli_rejects_missing_or_mismatched_gateway_before_preparation_build_or_azure_writes(self):
        for gateway in (None, {'publicUrl': 'https://another.example.com'}):
            with self.subTest(gateway=gateway), tempfile.TemporaryDirectory() as directory:
                config, state = fixture()
                state['outputs']['gateway'] = gateway
                root = Path(directory).resolve()
                workspace = local_paths(config, root)
                workspace.ensure()
                workspace.params.write_text('unchanged-input')
                state_file = workspace.state / 'latest.json'
                portal.protected_json(state_file, state)
                before = {path: path.read_bytes() for path in (workspace.params, state_file)}
                with mock.patch.object(portal, 'REPOSITORY', root), \
                     mock.patch.dict(os.environ, {'AZURE_ENV_NAME': config['environmentName'], 'PYTHONDONTWRITEBYTECODE': '1'}, clear=True), \
                     mock.patch.object(portal, 'load_configuration', return_value=config), \
                     mock.patch('deployment.helpers.current_foundation.application_state', return_value=state) as current, \
                     mock.patch.object(portal, 'source_bundle') as bundle, \
                     mock.patch.object(portal, 'run_json') as cli, \
                     mock.patch.object(portal, 'ArmTransport') as transport, \
                     mock.patch.object(portal, 'protected_json') as write:
                    with self.assertRaisesRegex(ValueError, 'Gateway public URL'):
                        portal.main(['--config', str(workspace.params), '--state-file', str(state_file), '--execute'])
                    current.assert_called_once_with(config, transport.return_value, 'portal')
                    for boundary in (bundle, cli, transport.return_value.request, write):
                        boundary.assert_not_called()
                self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_sql_preflight_rejects_password_authentication_before_reading_the_database(self):
        config, state = fixture()
        values = portal.deployment_inputs(config, state)
        server_id = values['sqlServerId']
        transport = mock.Mock()
        transport.request.return_value = {'statusCode': 200, 'body': {'id': server_id, 'properties': {
            'fullyQualifiedDomainName': values['sqlServer'], 'publicNetworkAccess': 'Disabled',
            'administrators': {'principalType': 'Group', 'sid': config['sqlAdministration']['entraDbaGroupId'],
                               'tenantId': config['tenantId'], 'azureADOnlyAuthentication': False}}}}
        with self.assertRaisesRegex(ValueError, 'Core SQL must be private and use the selected Entra DBA group'):
            portal.verify_database(config, server_id, values['sqlServer'], values['databaseResourceId'],
                                   transport, portal.checked)
        transport.request.assert_called_once_with(
            'GET', server_id + '?$expand=administrators/activedirectory&api-version=2023-08-01', None)

    def test_core_output_supplies_portal_schema_identity(self):
        config, state = fixture()
        output = state['outputs']['portal']
        self.assertNotIn('credentialBroker', state['outputs'])
        self.assertEqual(portal.deployment_inputs(config, state)['schemaIdentity'], output['schemaIdentity'])

    def test_portal_requires_runtime_schema_and_sql_outputs(self):
        for missing in ('runtimeIdentity', 'schemaIdentity', 'sharedSqlServer', 'sharedSqlServerId', 'databaseName', 'databaseId'):
            config, state = fixture()
            output = state['outputs']['portal']
            del output[missing]
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                portal.deployment_inputs(config, state)

    def test_environment_mismatch_cannot_target_another_foundation(self):
        for mutate in (
            lambda c, s: s.update(subscriptionId='other-subscription'),
            lambda c, s: s['outputs']['portal'].update(applicationName='ca-other-portal'),
            lambda c, s: s['outputs']['portal'].update(applicationId='/another/app'),
            lambda c, s: s['outputs']['portal'].update(runtimeIdentity={'id': '/another/identity'}),
            lambda c, s: s['outputs']['portal'].update(sharedSqlServer='other.database.windows.net'),
            lambda c, s: c['portal'].pop('authentication'),
        ):
            config, state = fixture()
            mutate(config, state)
            with self.subTest(mutation=mutate), self.assertRaises(ValueError):
                portal.deployment_inputs(config, state)

    def test_existing_vault_signing_key_is_not_rotated(self):
        config, state = fixture()
        transport = mock.Mock()
        transport.request.return_value = {'statusCode': 200, 'body': {}}
        with mock.patch.object(portal, 'prepare_secret') as prepare:
            self.assertEqual(portal.signing_secret(config, portal.deployment_inputs(config, state), transport), '')
        prepare.assert_not_called()
        self.assertEqual(transport.request.call_args.args[0], 'GET')

    def test_signing_key_is_created_only_when_absent(self):
        config, state = fixture()
        transport = mock.Mock()
        transport.request.return_value = {'statusCode': 404}
        with mock.patch.object(portal, 'prepare_secret', return_value={'portalAuthenticationSecret': 'new-secret'}) as prepare:
            self.assertEqual(portal.signing_secret(config, portal.deployment_inputs(config, state), transport), 'new-secret')
        prepare.assert_called_once()
        transport.request.return_value = {'statusCode': 403}
        with self.assertRaises(ValueError):
            portal.signing_secret(config, portal.deployment_inputs(config, state), transport)

    def release(self, schema_failure=False, public_failure=False, readiness_failure=False):
        config, state = fixture()
        values = portal.deployment_inputs(config, state)
        values['modelAvailability'] = portal.responses_catalog.portal_catalog(values['modelAvailability'], RESPONSES_MODELS)
        values.update(signingSecret='synthetic-signing-value', imageDigest='sha256:' + 'a' * 64)
        phases = []
        self.deployment_values = []
        transport = mock.Mock()
        transport.request.return_value = {'statusCode': 200, 'body': {'name': 'schema-execution'}}
        def schema(*args):
            phases.append('sql')
            if schema_failure:
                raise ValueError('schema failed')
        def deploy(config, values, *args):
            phases.append('application' if values['deployApplication'] else 'database')
            self.deployment_values.append(copy.deepcopy(values))
        def public(*args, api_authentication=False):
            phases.append('bearer-trial' if api_authentication else 'public')
            if public_failure:
                raise ValueError('public failed')
        def tls_ready(*args, **kwargs):
            phases.append('tls-ready')
            if readiness_failure:
                raise ValueError('readiness failed')
            return {'protocol': 'Https', 'port': 443}
        def run_schema(selected, component, arm, identity, prepare, wait, *, image_digest):
            prepare()
            job = portal.group_scope(selected) + '/providers/Microsoft.App/jobs/caj-' + selected['resourceStem'] + '-psql'
            response = arm.request('POST', job + '/start?api-version=' + portal.APP_API, None)
            wait(selected, response['body']['name'], arm)
        with mock.patch.object(portal, 'deploy_template', side_effect=deploy), \
             mock.patch.object(portal, 'wait_schema', side_effect=schema), \
             mock.patch.object(portal, 'configure_portal_callback_waf', side_effect=lambda *a: phases.append('callback-waf')), \
             mock.patch.object(portal, 'configure_data_waf', side_effect=lambda *a, **k: phases.append('data-waf')), \
             mock.patch.object(portal, 'wait_application', side_effect=lambda *a, **k: phases.append('ready')) as wait, \
             mock.patch.object(portal, 'require_appgw_backend_tls_ready', side_effect=tls_ready), \
             mock.patch.object(portal, 'verify_public', side_effect=public), \
             contextlib.redirect_stdout(io.StringIO()):
            if schema_failure or public_failure or readiness_failure:
                error = 'schema failed' if schema_failure else 'public failed' if public_failure else 'readiness failed'
                with self.assertRaisesRegex(ValueError, error):
                    portal.deploy_release(config, values, {}, transport, state=state,
                                          client_prepare=lambda *a, **k: None, sql_migrate=run_schema)
            else:
                release = portal.deploy_release(config, values, {}, transport, state=state,
                                                client_prepare=lambda *a, **k: None, sql_migrate=run_schema)
                self.assertEqual(release['backendTls'], {'protocol': 'Https', 'port': 443})
                wait.assert_called_once_with(config, transport, expected_image_digest=values['imageDigest'],
                                             expected_model_availability=values['modelAvailability'])
        transport.request.assert_called_once_with('POST', portal.group_scope(config)
            + '/providers/Microsoft.App/jobs/caj-' + config['resourceStem'] + '-psql/start?api-version=' + portal.APP_API, None)
        return phases

    def test_schema_failure_preserves_running_application(self):
        self.assertEqual(self.release(schema_failure=True), ['database', 'sql'])

    def test_update_order_includes_public_verification(self):
        self.assertEqual(self.release(), ['database', 'sql', 'callback-waf', 'data-waf', 'application',
                                          'ready', 'tls-ready', 'public', 'bearer-trial'])

    def test_second_phase_reuses_existing_secret_versions(self):
        self.release()
        first, second = self.deployment_values
        self.assertEqual(first['signingSecret'], 'synthetic-signing-value')
        self.assertEqual(second['signingSecret'], '')

    def test_portal_public_health_failure_stops_bearer_trial_verification(self):
        self.assertEqual(self.release(public_failure=True),
                         ['database', 'sql', 'callback-waf', 'data-waf', 'application',
                          'ready', 'tls-ready', 'public'])

    def test_tls_readiness_failure_stops_public_verification(self):
        self.assertEqual(self.release(readiness_failure=True),
                         ['database', 'sql', 'callback-waf', 'data-waf', 'application',
                          'ready', 'tls-ready'])

    def test_application_waits_for_expected_image_and_catalog_in_app_and_ready_revision(self):
        config, _ = fixture()
        digest = 'sha256:' + 'a' * 64
        expected = 'crtestsampleapp.azurecr.io/portal@' + digest
        revision = 'ca-test-sample-portal--expected'
        availability = json.dumps({'schemaVersion': 1, 'responses': RESPONSES_MODELS, 'apis': {
            'openai-inference-v1': {'responses-create': ['synthetic-deployment'], 'codex-models': []},
        }})
        def container(image, catalog):
            return {'name': 'portal', 'image': image, 'env': [{'name': 'PORTAL_MODEL_AVAILABILITY', 'value': catalog}]}
        def app(image, catalog=availability, **ingress):
            return {'properties': {'provisioningState': 'Succeeded',
                'latestRevisionName': revision, 'latestReadyRevisionName': revision,
                'configuration': {'ingress': {'targetPort': 3000, 'external': True, **ingress}},
                'template': {'containers': [container(image, catalog)]}}}
        def ready(image, catalog=availability):
            return {'properties': {'healthState': 'Healthy', 'provisioningState': 'Provisioned',
                'runningState': 'Running', 'template': {'containers': [container(image, catalog)]}}}
        transport = mock.Mock()
        transport.request.side_effect = [{'statusCode': 200, 'body': body} for body in (
            app('old-healthy-image'), app(expected, allowInsecure=True), app(expected), ready('old-healthy-image'),
            app(expected, 'old-catalog'), app(expected), ready(expected, 'old-catalog'), app(expected), ready(expected))]
        ticks = [0]
        def sleep(seconds):
            ticks[0] += seconds
        result = portal.wait_application(config, transport, expected_image_digest=digest,
                                        expected_model_availability=availability, timeout=55, progress=mock.Mock(),
                                        sleep=sleep, monotonic=lambda: ticks[0])
        self.assertEqual(result, {'revision': revision, 'expectedImageVerified': True})
        self.assertEqual(ticks[0], 50)
        self.assertEqual(transport.request.call_count, 9)
        self.assertTrue(all(call.args[0] == 'GET' for call in transport.request.call_args_list))

    def test_public_health_uses_explicit_protocol_headers_and_requires_no_store(self):
        for cacheable in (False, True):
            reply = (200, {'status': 'ok', 'service': 'egakumi-portal'},
                     'public, max-age=3600' if cacheable else 'no-store')
            times = iter([0, 0, 2])
            with self.subTest(cacheable=cacheable), mock.patch.object(
                    portal, 'read_public_json', return_value=reply) as read:
                if cacheable:
                    with self.assertRaisesRegex(ValueError, 'public health check'):
                        portal.verify_public('https://portal.example.com', timeout=1,
                            sleep=lambda _: None, monotonic=lambda: next(times))
                else:
                    portal.verify_public('https://portal.example.com', timeout=1,
                        sleep=lambda _: None, monotonic=lambda: next(times))
            read.assert_called_once_with('https://portal.example.com/api/health',
                accept='application/json', user_agent='egakumi-portal-deployment/1.0', timeout=20)

    def test_public_health_rejects_coerced_status_and_nonexact_json(self):
        expected = {'status': 'ok', 'service': 'egakumi-portal'}
        for reply in (('200', expected, 'no-store'), (True, expected, 'no-store'),
                      (200, [], 'no-store'), (200, {'status': True, 'service': 'egakumi-portal'}, 'no-store'),
                      (200, {**expected, 'extra': 'synthetic'}, 'no-store'), (200, expected, True)):
            ticks = iter([0, 0, 2])
            with self.subTest(reply=reply), mock.patch.object(portal, 'read_public_json', return_value=reply):
                with self.assertRaisesRegex(ValueError, 'public health check'):
                    portal.verify_public('https://portal.example.com', timeout=1,
                        sleep=lambda _: None, monotonic=lambda: next(ticks))


    def test_portal_template_passes_the_deployment_catalog_to_the_running_container(self):
        template = compile_bicep('apps/portal/deploy/main.bicep')
        module, = [item for item in template_resources(template)
                   if 'modelAvailability' in item.get('properties', {}).get('parameters', {})]
        self.assertEqual(module['properties']['parameters']['modelAvailability']['value'],
                         "[parameters('modelAvailability')]")
        app = module['properties']['template']
        self.assertIn("'PORTAL_MODEL_AVAILABILITY', parameters('modelAvailability')", app['variables']['variables'])
        resource, = [item for item in template_resources(app) if item['type'] == 'Microsoft.App/containerApps']
        container, = resource['properties']['template']['containers']
        self.assertIn("items(variables('variables'))", container['env'])

    def test_plan_does_not_authenticate_or_write_to_azure(self):
        config, state = fixture()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = local_paths(config, root)
            workspace.ensure()
            state_file = workspace.state / 'latest.json'
            state_file.write_text(json.dumps(state), encoding='utf-8')
            with mock.patch.object(portal, 'REPOSITORY', root), \
                 mock.patch.dict(os.environ, {'AZURE_ENV_NAME': config['environmentName'], 'PYTHONDONTWRITEBYTECODE': '1'}, clear=True), \
                 mock.patch.object(portal, 'load_configuration', return_value=config), \
                 mock.patch.object(portal, 'source_bundle', return_value=(b'public', 'checksum')), \
                 mock.patch.object(portal, 'reusable_image', return_value=None), \
                 mock.patch.object(portal.responses_catalog, 'read_models') as read_models, \
                 mock.patch.object(portal, 'ArmTransport') as transport, \
                 mock.patch.object(portal, 'run_json') as cli, \
                 mock.patch.object(portal, 'prepare_secret') as prepare, \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                arguments = ['--config', str(workspace.params), '--state-file', str(state_file)]
                for options in ([], ['--allow-empty-responses']):
                    output.seek(0)
                    output.truncate()
                    self.assertEqual(portal.main(arguments + options), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result['azureWrites'], 0)
            self.assertTrue(result['responsesCatalogPending'])
            read_models.assert_not_called()
            self.assertFalse(result['azdUpRequired'])
            transport.assert_not_called()
            cli.assert_not_called()
            prepare.assert_not_called()
            saved = json.loads((workspace.state / 'portal-plan.json').read_text(encoding='utf-8'))
            self.assertNotIn('signingSecret', saved['parameters'])


if __name__ == '__main__':
    unittest.main()
