"""APIMの作成前・Entra登録後の境界を合成応答で確認する。"""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from uuid import UUID

from deployment import prepare_gateway_federation as federation
from deployment.helpers.credential_provider_federation import PROVIDER_API, provider_properties


def guid(number):
    return str(UUID(int=number, version=4))


class PrepareGatewayFederationTests(TestCase):
    def setUp(self):
        self.provider = {
            'name': 'graph-delegated-a', 'sourceName': 'graph-delegated', 'displayName': 'Synthetic Graph',
            'clientId': guid(4), 'oauthTenantId': guid(1), 'resourceUri': 'https://graph.microsoft.com',
        }
        self.apim = '/subscriptions/' + guid(10) + '/resourceGroups/rg-fixture/providers/Microsoft.ApiManagement/service/apim-fixture'
        self.subject = {'issuer': f'https://login.microsoftonline.com/{guid(1)}/v2.0',
                        'subject': 'synthetic-provider-subject-a', 'audience': federation.AUDIENCE}

    def test_preparation_creates_a_missing_provider_and_reads_the_registered_subject(self):
        path = self.apim + '/authorizationProviders/' + self.provider['name']
        expected = provider_properties(self.provider, 'apim-fixture')
        actual = {**expected, 'oauth2': {**expected['oauth2'], 'federatedIdentityCredentialsProperties': self.subject}}
        request = Mock(side_effect=[{'statusCode': 404}, {'statusCode': 201}])
        read_back = Mock(return_value={'statusCode': 200, 'body': {'id': path, 'properties': actual}})
        context = SimpleNamespace(
            service_id=Mock(return_value=self.apim),
            verify_resource=Mock(return_value={'properties': {'virtualNetworkType': 'Internal'},
                                               'identity': {'principalId': guid(11)}}),
            request=request, transport=SimpleNamespace(request=read_back),
        )
        rows = federation.federation_inventory(context, [self.provider], create=True)
        self.assertEqual(rows, [{'providerName': self.provider['name'], 'clientId': guid(4), **self.subject}])
        request.assert_called_with('PUT', path, PROVIDER_API, {'properties': expected}, headers={'If-None-Match': '*'})
        read_back.assert_called_once_with('GET', path + '?api-version=' + PROVIDER_API)

    def test_verification_rejects_an_unprepared_provider_without_creating_it(self):
        request = Mock(return_value={'statusCode': 404})
        context = SimpleNamespace(
            service_id=Mock(return_value=self.apim),
            verify_resource=Mock(return_value={'properties': {'virtualNetworkType': 'Internal'},
                                               'identity': {'principalId': guid(11)}}),
            request=request,
        )
        with self.assertRaisesRegex(ValueError, 'could not be read'):
            federation.federation_inventory(context, [self.provider], create=False)
        self.assertEqual([call.args[0] for call in request.call_args_list], ['GET'])

    def test_verify_entra_checks_secretless_app_and_exact_audience_and_subject(self):
        app = {'id': guid(5), 'appId': guid(4), 'signInAudience': 'AzureADMyOrg',
               'passwordCredentials': [], 'keyCredentials': []}
        expected = {guid(4): {(self.subject['issuer'], self.subject['subject'], federation.AUDIENCE)}}
        account = {'id': guid(10), 'tenantId': guid(1)}
        config = {'subscriptionId': guid(10), 'tenantId': guid(1)}
        registered = {'issuer': self.subject['issuer'], 'subject': self.subject['subject'],
                      'audiences': [federation.AUDIENCE]}
        federation.verify_entra(config, expected, execute=Mock(side_effect=[account, app, [registered]]))
        with self.assertRaisesRegex(ValueError, 'differ from the selected Azure identities'):
            wrong = {**registered, 'subject': 'different-subject'}
            federation.verify_entra(config, expected, execute=Mock(side_effect=[account, app, [wrong]]))

    def test_verify_uses_the_active_cli_account_before_looking_up_an_application(self):
        config = {'subscriptionId': guid(10), 'tenantId': guid(1)}
        execute = Mock(return_value={'id': guid(12), 'tenantId': guid(11)})
        with self.assertRaisesRegex(ValueError, 'Sign in to the Azure subscription'):
            federation.verify_entra(config, {guid(4): set()}, execute=execute)
        execute.assert_called_once_with(['az', 'account', 'show', '-o', 'json'])
