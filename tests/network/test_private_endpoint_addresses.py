"""PE に付随する NIC の指定名と、PE 完了後に全 NIC の IP を読む依存順を検査する。

Azure へは接続しない。NIC 名を静的に参照したことで PE 作成前に output の
読み取りが走る不具合を防ぐため、PE → 読み取り module → 最終 output を照合する。
"""
import unittest

from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


def nested_templates(template, parameters=None):
    """共通モジュールを呼び出し元ごとに区別し、渡された ARM 式も返す。"""
    yield template, parameters or {}
    for resource in template_resources(template):
        if resource['type'] == 'Microsoft.Resources/deployments':
            properties = resource['properties']
            yield from nested_templates(properties['template'], properties.get('parameters'))


class PrivateEndpointAddressTests(unittest.TestCase):
    """NIC/IP の推測や単一 IP の決めつけを避けた ARM 構造を確認する。"""

    @classmethod
    def setUpClass(cls):
        core = compile_bicep('infra/main.bicep')
        cls.templates = [
            *nested_templates(core),
            *nested_templates(compile_bicep('infra/modules/firewall-ca/prerequisites.bicep')),
            *nested_templates(compile_bicep('infra/modules/firewall-ca/private-endpoints.bicep')),
        ]
        deployments = {item['name']: item['properties'] for item in core['resources']
                       if item['type'] == 'Microsoft.Resources/deployments'}
        cls.services = deployments["[format('{0}-private-endpoints', variables('stem'))]"]
        cls.certificate = deployments["[format('{0}-certificate-network', variables('stem'))]"]
        certificate_resources = cls.certificate['template']['resources']
        cls.certificate_links = {name: certificate_resources[name]['properties'] for name in ('tlsVaultPe', 'blobPe')}

    def test_each_new_endpoint_assigns_its_nic_the_same_stem_and_purpose(self):
        # 途中の pep- は合成環境名の一部なので、そのまま残す。
        stem = 'fixture-pep-test'
        parameters = {
            'stem': stem, 'resourcePrefix': stem, 'resourceStem': stem,
            'rootVaultResourceId': '/synthetic/vaults/root',
            'certificateVaultResourceId': '/synthetic/vaults/intermediate',
            'foundryAuditCollectors': [{'key': 'synthetic', 'endpointSuffix': 'audit-foundry-test-blob'}],
        }
        names = []
        for template, inputs in self.templates:
            for endpoint in template_resources(template):
                if endpoint['type'] != 'Microsoft.Network/privateEndpoints' or endpoint.get('existing'):
                    continue
                values = parameters.copy()
                if 'nameSuffix' in inputs:
                    values['nameSuffix'] = PolicyExpression(inputs['nameSuffix']['value'], {}).evaluate(parameters)
                expression = PolicyExpression('[true()]', template.get('variables', {}))
                count = expression.resolve(endpoint.get('copy', {}).get('count', 1), values)
                for index in range(count):
                    name = expression.resolve(endpoint['name'], values, index)
                    names.append(name)
                    with self.subTest(endpoint=name):
                        nic_name = expression.resolve(endpoint['properties']['customNetworkInterfaceName'], values, index)
                        self.assertEqual(nic_name, 'nic-' + name.removeprefix('pep-'))
        purposes = (
            'foundry-language', 'foundry-audio', 'foundry-creative', 'foundry-workflow', 'foundry-document',
            'kv', 'kv-api', 'kv-tls', 'sql', 'pii-receipts', 'audit-event-hub',
            'audit-platform-blob', 'audit-document-intelligence-blob', 'audit-foundry-test-blob',
            'acr', 'certificate-blob', 'ops',
            # Firewall CA の事前構築でも、共用の ACR と証明書 Blob を同じ名前で作成する。
            'acr', 'certificate-blob', 'kv-rca', 'kv-ica',
        )
        self.assertCountEqual(names, [f'pep-{stem}-{purpose}' for purpose in purposes])

    @staticmethod
    def readers(resources):
        """新規設備ではなく、PE の後段に置いた読み取り deployment を返す。"""
        return {item["name"]: item for item in resources
                if item["type"] == "Microsoft.Resources/deployments"}

    def test_readers_depend_on_created_endpoint_and_take_actual_nic_ids(self):
        service_readers = self.readers(self.services['template']['resources'])
        for reader_name, suffix in (('foundry-language-private-endpoint-addresses', 'foundry-language'),
                                    ('foundry-audio-private-endpoint-addresses', 'foundry-audio'),
                                    ('foundry-creative-private-endpoint-addresses', 'foundry-creative'),
                                    ('foundry-workflow-private-endpoint-addresses', 'foundry-workflow'),
                                    ('foundry-document-private-endpoint-addresses', 'foundry-document'),
                                    ('vault-private-endpoint-addresses', 'kv'),
                                    ('apim-vault-private-endpoint-addresses', 'kv-api')):
            with self.subTest(reader=reader_name):
                reader = service_readers[reader_name]
                endpoint_id = ("resourceId('Microsoft.Network/privateEndpoints', "
                               f"format('pep-{{0}}-{suffix}', parameters('resourcePrefix')))")
                self.assertEqual(reader["dependsOn"], [f"[{endpoint_id}]"])
                value = reader["properties"]["parameters"]["privateEndpointNicIds"]["value"]
                self.assertIn(f"reference({endpoint_id}, '2024-05-01').networkInterfaces", value)
                self.assertIn("lambdaVariables('nic').id", value)
        for name, link in self.certificate_links.items():
            with self.subTest(endpoint=name):
                resources = link['template']['resources']
                endpoint, = [resource for resource in resources if resource['type'] == 'Microsoft.Network/privateEndpoints']
                reader, = self.readers(resources).values()
                endpoint_id = f"resourceId('Microsoft.Network/privateEndpoints', {endpoint['name'][1:-1]})"
                self.assertEqual(reader['dependsOn'], [f'[{endpoint_id}]'])
                value = reader['properties']['parameters']['privateEndpointNicIds']['value']
                self.assertEqual(value, f"[map(reference({endpoint_id}, '{endpoint['apiVersion']}').networkInterfaces, "
                                        "lambda('nic', lambdaVariables('nic').id))]")

    def test_reader_only_reads_every_nic_and_every_ip_configuration(self):
        for child, inputs in self.templates:
            if 'privateEndpointNicIds' not in inputs:
                continue
            source = inputs['privateEndpointNicIds']['value']
            self.assertTrue(source.startswith('[map(reference('), source)
            self.assertTrue(source.endswith(".networkInterfaces, lambda('nic', lambdaVariables('nic').id))]"), source)
            self.assertEqual(child["resources"], [])
            self.assertEqual(child["parameters"]["privateEndpointNicIds"]["minLength"], 1)
            output = child["outputs"]["privateIpsByNic"]["copy"]
            self.assertEqual(output["count"], "[length(parameters('privateEndpointNicIds'))]")
            value = output["input"]
            self.assertIn("parameters('privateEndpointNicIds')[copyIndex()]", value)
            self.assertIn("'Microsoft.Network/networkInterfaces'", value)
            self.assertIn("last(split(parameters('privateEndpointNicIds')[copyIndex()], '/'))", value)
            self.assertIn(".ipConfigurations", value)
            self.assertIn("lambdaVariables('config').properties.privateIPAddress", value)

    def test_output_and_tls_network_rules_use_completed_readers(self):
        outputs = self.services['template']['outputs']
        for output_name, reader_name in (("foundryPrivateIps", "foundry-language-private-endpoint-addresses"),
                                         ("foundryPrivateIps", "foundry-audio-private-endpoint-addresses"),
                                         ("foundryPrivateIps", "foundry-creative-private-endpoint-addresses"),
                                         ("foundryPrivateIps", "foundry-workflow-private-endpoint-addresses"),
                                         ("foundryPrivateIps", "foundry-document-private-endpoint-addresses"),
                                         ("keyVaultPrivateIps", "vault-private-endpoint-addresses"),
                                         ("apimKeyVaultPrivateIps", "apim-vault-private-endpoint-addresses")):
            value = outputs[output_name]["value"]
            self.assertIn("union(createArray(), flatten(", value)
            self.assertIn("resourceId('Microsoft.Resources/deployments', '" + reader_name + "')", value)
            self.assertIn(".outputs.privateIpsByNic.value", value)
            self.assertNotIn("Microsoft.Network/networkInterfaces", value)
        for name, link in self.certificate_links.items():
            with self.subTest(endpoint=name):
                template = link['template']
                reader, = self.readers(template['resources']).values()
                value = template['outputs']['privateIps']['value']
                self.assertIn("union(createArray(), flatten(", value)
                self.assertIn(f"reference(resourceId('Microsoft.Resources/deployments', {reader['name'][1:-1]})", value)
                self.assertIn('.outputs.privateIpsByNic.value', value)
                self.assertNotIn('Microsoft.Network/networkInterfaces', value)
        certificate_resources = self.certificate['template']['resources']
        for rule_name in ('sharedRulesOnNsg', 'allow'):
            with self.subTest(rule=rule_name):
                rule = certificate_resources[rule_name]
                for name in self.certificate_links:
                    self.assertIn(name, rule['dependsOn'])
                    self.assertIn(f"map(reference('{name}').outputs.privateIps.value, "
                                  "lambda('ip', format('{0}/32', lambdaVariables('ip'))))", rule['properties'])
                self.assertIn("map(parameters('registryPrivateIps'), "
                              "lambda('ip', format('{0}/32', lambdaVariables('ip'))))", rule['properties'])

    def test_ai_accounts_use_separate_private_endpoints_and_service_dns_zones(self):
        template = self.services['template']
        cognitive_zone = [{'name': 'cognitive', 'properties': {
            'privateDnsZoneId': "[parameters('privateDnsZoneIds').foundryCognitive]"}}]
        foundry_zones = "[variables('foundryPrivateDnsZoneConfigs')]"
        for suffix, account, zones in (('foundry-language', 'foundryLanguage', foundry_zones),
                                       ('foundry-audio', 'foundryAudio', foundry_zones),
                                       ('foundry-creative', 'foundryCreative', foundry_zones),
                                       ('foundry-workflow', 'foundryWorkflow', foundry_zones),
                                       ('foundry-document', 'documentIntelligence', cognitive_zone)):
            with self.subTest(account=account):
                key = f"format('pep-{{0}}-{suffix}',"
                endpoint, = [resource for resource in template['resources']
                             if resource['type'] == 'Microsoft.Network/privateEndpoints'
                             and key in resource['name']]
                connection, = endpoint['properties']['privateLinkServiceConnections']
                self.assertEqual(connection['properties'], {
                    'privateLinkServiceId': f"[parameters('serviceResourceIds').{account}]",
                    'groupIds': ['account'],
                })
                dns, = [resource for resource in template['resources']
                        if resource['type'].endswith('/privateDnsZoneGroups') and key in resource['name']]
                self.assertEqual(dns['properties']['privateDnsZoneConfigs'], zones)

    def test_vault_endpoints_share_the_private_dns_zone_with_distinct_vault_targets(self):
        resources = self.services['template']['resources']
        bindings = (
            ('kv', "[parameters('serviceResourceIds').keyVault]"),
            ('kv-api', "[parameters('serviceResourceIds').apimVault]"),
        )
        for suffix, target in bindings:
            key = f"format('pep-{{0}}-{suffix}',"
            endpoint, = [resource for resource in resources if resource['type'] == 'Microsoft.Network/privateEndpoints'
                         and key in resource['name']]
            connection, = endpoint['properties']['privateLinkServiceConnections']
            self.assertEqual(connection['properties']['privateLinkServiceId'], target)
            self.assertEqual(connection['properties']['groupIds'], ['vault'])
            zone, = [resource for resource in resources if resource['type'].endswith('/privateDnsZoneGroups')
                     and key in resource['name']]
            self.assertEqual(zone['properties']['privateDnsZoneConfigs'], [
                {'name': 'vault', 'properties': {'privateDnsZoneId': "[parameters('privateDnsZoneIds').keyVault]"}}])
        tls_link = self.certificate_links['tlsVaultPe']
        tls_parameters = tls_link['parameters']
        self.assertEqual(tls_parameters['serviceId']['value'], "[parameters('tlsVaultId')]")
        self.assertEqual(tls_parameters['groupId']['value'], 'vault')
        self.assertEqual(tls_parameters['zoneId']['value'], "[parameters('vaultPrivateDnsZoneId')]")
        tls_resources = tls_link['template']['resources']
        endpoint, = [resource for resource in tls_resources if resource['type'] == 'Microsoft.Network/privateEndpoints']
        connection, = endpoint['properties']['privateLinkServiceConnections']
        self.assertEqual(connection['properties'], {
            'privateLinkServiceId': "[parameters('serviceId')]",
            'groupIds': ["[parameters('groupId')]"],
        })
        zone, = [resource for resource in tls_resources if resource['type'].endswith('/privateDnsZoneGroups')]
        self.assertEqual(zone['properties']['privateDnsZoneConfigs'], [
            {'name': "[parameters('groupId')]", 'properties': {'privateDnsZoneId': "[parameters('zoneId')]"}}])
        service_dns_zones = self.services['parameters']['privateDnsZoneIds']['value']
        self.assertEqual(self.certificate['parameters']['vaultPrivateDnsZoneId']['value'],
                         service_dns_zones[:-1] + '.keyVault]')
        self.assertIn("format('{0}-certificate-storage', variables('stem'))",
                      self.certificate['parameters']['tlsVaultId']['value'])
        self.assertIn('.outputs.vaultId.value', self.certificate['parameters']['tlsVaultId']['value'])


if __name__ == "__main__":
    unittest.main()
