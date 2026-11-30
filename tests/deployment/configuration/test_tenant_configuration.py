"""現在の構築設定を、共通テナントの合成IDとオフライン応答で検証する。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from uuid import UUID

from deployment import lifecycle
from deployment.helpers import configuration
from deployment.helpers.apim_authentication import entra_authentication_settings
from tests.support.configuration_fixtures import CORE, connection_fixture, fixture, public_parameters
from tests.support.schema_helpers import local_schema_validator, read_schema


OTHER_TENANT = '22222222-2222-4222-8222-222222222222'


class TenantConfigurationTests(unittest.TestCase):
    def normalize(self, raw):
        return configuration.normalize_configuration(raw, base_directory=CORE / 'params')

    def test_shared_tenant_reaches_api_authentication_oauth_and_arm_parameters(self):
        raw = public_parameters()
        raw['configFile'] = str(CORE / 'infra/config/dev.json')
        portal_app_id = str(UUID(int=55, version=4))
        raw['portal']['authentication'] = {'clientId': portal_app_id}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'environment.json'
            path.write_text(json.dumps(raw), encoding='utf-8')
            config = configuration.load_configuration(path)
        tenant_id = raw['tenantId']
        self.assertEqual(config['tenantId'], tenant_id)
        self.assertEqual(entra_authentication_settings(config)['tenantId'], tenant_id)
        credential = config['gateway']['authentication']['credentialLogin']['identity']
        self.assertEqual(credential['tenantId'], tenant_id)
        self.assertEqual(config['portal']['authentication'], {'clientId': portal_app_id})

        provider = next(item for item in config['credentialProviders'] if item['name'] == 'graph-delegated')
        self.assertEqual(provider['oauthTenantId'], tenant_id)
        arm = lifecycle.parameters(config, 'core')['parameters']['configuration']['value']
        self.assertEqual(arm['tenantId'], tenant_id)

    def test_personal_oauth_provider_defaults_to_the_environment_tenant(self):
        raw = connection_fixture()
        del raw['credentialProviders'][0]['oauthTenantId']
        config = self.normalize(raw)
        self.assertEqual(config['credentialProviders'][0]['oauthTenantId'], config['tenantId'])
        self.assertEqual(config['apiDefinitions'][0]['credentialConnection']['mode'], 'personal')

    def test_fixed_downstream_connection_requires_the_environment_tenant(self):
        raw = connection_fixture()
        del raw['gateway']['authentication']['credentialLogin']
        raw['apiDefinitions'] = []
        raw['credentialProviders'][0].update(oauthTenantId=OTHER_TENANT, connectionNames=['fixture-service'])
        with self.assertRaisesRegex(configuration.ConfigurationError, 'oauthTenantId'):
            self.normalize(raw)

    def test_requires_a_valid_tenant_id(self):
        raw = fixture()
        del raw['tenantId']
        with self.assertRaisesRegex(configuration.ConfigurationError, 'tenantId'):
            self.normalize(raw)
        for value in (None, '', False, [], 'invalid', '00000000-0000-0000-0000-000000000000'):
            with self.subTest(value=value), self.assertRaisesRegex(configuration.ConfigurationError, 'tenantId'):
                self.normalize({**raw, 'tenantId': value})

    def test_arm_transport_acquires_token_for_the_selected_tenant_and_subscription(self):
        config = self.normalize(fixture())
        transport = lifecycle.ArmTransport(config)
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.headers = {}
        response.read.return_value = b'{}'
        auth = {'accessToken': 'OFFLINE_FIXTURE', 'expires_on': 9999999999}
        with (mock.patch.object(lifecycle, 'arm_access_token', return_value=auth) as acquire,
              mock.patch.object(transport.opener, 'open', return_value=response) as open_request):
            transport.request('GET', f"/subscriptions/{config['subscriptionId']}/resourcegroups?api-version=2022-09-01")
        acquire.assert_called_once_with(config['subscriptionId'], config['tenantId'])
        self.assertEqual(transport.tenant, config['tenantId'])
        self.assertIn(f"/subscriptions/{config['subscriptionId']}/", open_request.call_args.args[0].full_url)

    def test_azd_rejects_mismatched_tenant_before_starting_tools(self):
        config = self.normalize(fixture())
        with (
            mock.patch.dict('os.environ', {'AZURE_TENANT_ID': OTHER_TENANT,
                                           'AZURE_ENV_NAME': config['environmentName']}, clear=True),
            mock.patch.object(lifecycle, 'load_firewall_tls_inspection', return_value={}),
            mock.patch.object(lifecycle.shutil, 'which', side_effect=AssertionError('Tool must not start')),
        ):
            with self.assertRaisesRegex(lifecycle.DeploymentError, 'AZURE_TENANT_ID'):
                lifecycle.local_preflight(config)

    def test_azure_cli_requires_the_selected_subscription_and_tenant(self):
        config = self.normalize(fixture())
        subscription_id = config['subscriptionId']
        account = {'id': subscription_id, 'tenantId': config['tenantId']}
        with mock.patch.object(lifecycle, 'run', return_value=account) as run:
            lifecycle.azure_preflight(config)
            run.assert_called_once_with(['az', 'account', 'show', '--subscription', subscription_id, '-o', 'json'])
        for incorrect in ({'tenantId': OTHER_TENANT}, {'id': str(UUID(int=33, version=4))}):
            with self.subTest(incorrect=incorrect):
                with mock.patch.object(lifecycle, 'run', return_value={**account, **incorrect}):
                    with self.assertRaisesRegex(lifecycle.DeploymentError, 'tenant/subscription'):
                        lifecycle.azure_preflight(config)

    def test_deployment_state_records_the_same_tenant_and_subscription(self):
        config = self.normalize(fixture())
        state = lifecycle.state_from_outputs(config, {})
        for key in ('subscriptionId', 'tenantId', 'resourceStem', 'resourceGroupNames'):
            self.assertEqual(state[key], config[key])

    def test_public_and_internal_schemas_require_the_current_tenant_id(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest('jsonschema is available in the integration venv')
        for name, sample in (('params', public_parameters()), ('configuration', fixture())):
            with self.subTest(schema=name):
                schema = read_schema(name)
                jsonschema.Draft202012Validator.check_schema(schema)
                validator = local_schema_validator(schema)
                validator.validate(sample)
                del sample['tenantId']
                with self.assertRaisesRegex(jsonschema.ValidationError, 'tenantId'):
                    validator.validate(sample)
