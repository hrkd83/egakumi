"""GatewayのFQDNと証明書対象を、Azure作成前に同じ設定から検査する。"""
import unittest
from uuid import UUID

from tests.support.configuration_fixtures import configuration, fixture


class PublicDomainTests(unittest.TestCase):
    """公開名とDNS-01の委任先を正しく組にする。"""

    def test_omitted_certificate_names_cover_gateway_and_portal(self):
        config = configuration.normalize_configuration(fixture())
        self.assertEqual(config['certificate']['domainNames'], ['gateway.example.com', 'portal.example.com'])
        self.assertNotIn('managementApplication', config)

    def test_certificate_names_are_normalized_to_the_gateway_and_portal_order(self):
        raw = fixture()
        certificate = raw['certificate']
        certificate['domainNames'] = ['PORTAL.example.com', 'GATEWAY.example.com']
        zone_scope, name = certificate['azureDnsValidationZoneResourceId'].rsplit('/', 1)
        certificate['azureDnsValidationZoneResourceId'] = f'{zone_scope}/{name.upper()}'
        aliases = dict(certificate['azureDnsChallengeAliases'])
        certificate['azureDnsChallengeAliases']['gateway'] = aliases['gateway'].upper()
        config = configuration.normalize_configuration(raw)
        self.assertEqual(config['certificate']['domainNames'], ['gateway.example.com', 'portal.example.com'])
        self.assertEqual(config['certificate']['azureDnsValidationZoneResourceId'], f'{zone_scope}/{name}')
        self.assertEqual(config['certificate']['azureDnsChallengeAliases'], aliases)

    def test_certificate_requires_exact_hosts_for_independent_cname_delegation(self):
        for api_host, names in (
            ('example.com', ['*.example.com']),
            ('api.region.example.com', ['*.example.com']),
            ('gateway.other.example', ['*.example.com']),
        ):
            with self.subTest(api=api_host):
                raw = fixture()
                raw['gateway']['publicHostName'] = api_host
                raw['certificate']['domainNames'] = names
                with self.assertRaisesRegex(configuration.ConfigurationError, 'certificate.domainNames'):
                    configuration.normalize_configuration(raw)

    def test_gateway_host_and_certificate_names_are_valid(self):
        for host in (None, 'https://gateway.example.com', '*.example.com', '192.0.2.10'):
            raw = fixture()
            raw['gateway']['publicHostName'] = host
            with self.subTest(host=host), self.assertRaisesRegex(
                    configuration.ConfigurationError, 'gateway.publicHostName'):
                configuration.normalize_configuration(raw)
        for names in ([], ['*.*.example.com'], ['*.com'], ['https://gateway.example.com'],
                      ['*.example.com', '*.EXAMPLE.com'], ['*.192.0.2.10']):
            raw = fixture()
            raw['certificate']['domainNames'] = names
            with self.subTest(names=names), self.assertRaisesRegex(
                    configuration.ConfigurationError, 'certificate.domainNames'):
                configuration.normalize_configuration(raw)

    def test_validation_zone_and_aliases_are_scoped_and_distinct(self):
        for field, transform in (
            ('azureDnsValidationZoneResourceId', lambda cert: cert.update(
                azureDnsValidationZoneResourceId=cert['azureDnsValidationZoneResourceId'].replace(
                    cert['azureDnsSubscriptionId'], str(UUID(int=23, version=4))))),
            ('azureDnsChallengeAliases', lambda cert: cert['azureDnsChallengeAliases'].update(
                portal=cert['azureDnsChallengeAliases']['gateway'].upper())),
            ('azureDnsChallengeAliases', lambda cert: cert['azureDnsChallengeAliases'].update(
                gateway='unrelated.example.com')),
        ):
            raw = fixture()
            transform(raw['certificate'])
            with self.subTest(field=field), self.assertRaisesRegex(configuration.ConfigurationError, field):
                configuration.normalize_configuration(raw)
        raw = fixture()
        cert = raw['certificate']
        cert['azureDnsValidationZoneResourceId'] = cert['azureDnsValidationZoneResourceId'].rsplit('/', 1)[0] + '/example.com'
        with self.assertRaisesRegex(configuration.ConfigurationError, 'must be separate from the public hostnames'):
            configuration.normalize_configuration(raw)


if __name__ == '__main__':
    unittest.main()
