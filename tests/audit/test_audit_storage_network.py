"""Verify audit Blob PE/DNS staging with independently synthesized ARM data."""
import unittest

from tests.support.bicep_helpers import compile_bicep, template_resources
from tests.network.test_parameter_ip_ownership import NetworkArmExpression


class AuditExpression(NetworkArmExpression):
    def resolve(self, value, parameters, index=0):
        if isinstance(value, dict): return {key: self.resolve(item, parameters, index) for key, item in value.items()}
        if isinstance(value, list): return [self.resolve(item, parameters, index) for item in value]
        if isinstance(value, str) and value.startswith('[') and value.endswith(']'):
            return AuditExpression(value, self.template, self.cache).evaluate(parameters, index)
        return value

    def output_copy(self, name, parameters):
        copy = self.template['outputs'][name]['copy']
        return [self.resolve(copy['input'], parameters, i) for i in range(self.resolve(copy['count'], parameters))]

    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[0] == 'call' and tree[1] == 'reference':
            identity = self.evaluate(parameters, index, tree[2][0], bindings)
            return parameters['references'][identity]
        if tree[0] == 'call' and tree[1] in ('split', 'last'):
            values = [self.evaluate(parameters, index, item, bindings) for item in tree[2]]
            return values[0].split(values[1]) if tree[1] == 'split' else values[0][-1]
        if tree[0] == 'call' and tree[1] == 'toObject':
            rows, key, value = (self.evaluate(parameters, index, item, bindings) for item in tree[2])
            return {key(row): value(row) for row in rows}
        return super().evaluate(parameters, index, tree, bindings)


class AuditStorageNetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pe = compile_bicep('infra/modules/monitoring/audit-storage-private-endpoints.bicep')
        cls.dns = compile_bicep('infra/modules/monitoring/audit-storage-private-dns.bicep')
        cls.records = compile_bicep('infra/modules/monitoring/audit-storage-private-dns-records.bicep')
        cls.link = compile_bicep('infra/modules/monitoring/audit-storage-private-dns-link.bicep')
        cls.monitoring = compile_bicep('infra/modules/monitoring/monitoring-bindings.bicep')

    def parameters(self):
        return {'resourcePrefix': 'fixture-resources', 'location': 'japaneast', 'tags': {},
                'pepSubnetId': '/synthetic/network/subnets/private-endpoints',
                'auditStorage': {
                    'collectPlatform': {'id': '/synthetic/monitoring/storageAccounts/auditlocal', 'name': 'auditlocal'},
                    'collectDocumentIntelligence': {'id': '/synthetic/monitoring/storageAccounts/auditdocument', 'name': 'auditdocument'}}}

    def test_endpoint_outputs_preserve_all_nics_and_deduplicate_only_repeated_ips(self):
        parameters = self.parameters()
        extra_key = 'collectFoundry-creative-westus3'
        extra_suffix = 'audit-foundry-creative-abcde-blob'
        parameters['foundryAuditCollectors'] = [{'key': extra_key, 'endpointSuffix': extra_suffix}]
        parameters['auditStorage'][extra_key] = {'id': '/synthetic/monitoring/storageAccounts/auditextra', 'name': 'auditextra'}
        parameters['references'] = {}
        expected = {}
        for key, suffix, ips in (('collectPlatform', 'audit-platform-blob', ['10.70.1.12', '10.70.1.13', '10.70.1.14']),
                                 ('collectDocumentIntelligence', 'audit-document-intelligence-blob', ['10.70.1.15', '10.70.1.16', '10.70.1.17']),
                                 (extra_key, extra_suffix, ['192.0.2.18', '192.0.2.19', '192.0.2.20'])):
            name = 'pep-' + parameters['resourcePrefix'] + '-' + suffix
            endpoint_id = '/mock/Microsoft.Network/privateEndpoints/' + name
            # ARM assigned these opaque NIC names; the module must use the IDs.
            nic_ids = ['/synthetic/nics/' + suffix + '-first', '/synthetic/nics/' + suffix + '-second']
            parameters['references'][endpoint_id] = {'networkInterfaces': [{'id': identity} for identity in nic_ids]}
            deployment_id = '/mock/Microsoft.Resources/deployments/' + parameters['resourcePrefix'] + '-' + suffix + '-addresses'
            parameters['references'][deployment_id] = {'outputs': {
                'privateIpsByNic': {'value': [ips[:2], [ips[1], ips[2]]]}}}
            expected[key] = {'id': endpoint_id, 'storageAccountId': parameters['auditStorage'][key]['id'],
                             'networkInterfaceIds': nic_ids, 'privateIps': ips}
        expression = AuditExpression('[true()]', self.pe)
        output = expression.resolve(self.pe['outputs']['privateEndpoints']['value'], parameters)
        self.assertEqual(output, {key: row for key, row in expected.items() if key != extra_key})
        self.assertEqual(expression.output_copy('additionalPrivateEndpoints', parameters),
                         [{'key': extra_key, 'value': expected[extra_key]}])
        types = {resource['type'] for resource in self.pe['resources']}
        self.assertEqual(types, {'Microsoft.Network/privateEndpoints', 'Microsoft.Resources/deployments'})
        endpoint = next(resource for resource in self.pe['resources'] if resource['type'] == 'Microsoft.Network/privateEndpoints')
        self.assertEqual(endpoint['properties']['privateLinkServiceConnections'][0]['properties']['groupIds'], ['blob'])

    def test_maintenance_endpoint_targets_the_owned_blob_and_preserves_all_nic_addresses(self):
        parameters = self.parameters()
        parameters["maintenanceStorageId"] = "/synthetic/maintenance/storageAccounts/sampleops"
        parameters["foundryAuditCollectors"] = [{"key": "example", "endpointSuffix": "audit-example-blob"}]
        name = parameters["resourcePrefix"] + "-ops"
        parameters["references"] = {
            "/mock/Microsoft.Resources/deployments/" + name + "-addresses": {
                "outputs": {"privateIpsByNic": {"value": [["192.0.2.12"], ["192.0.2.13", "192.0.2.14"]]}}}}
        expr = AuditExpression("[true()]", self.pe)
        endpoint = next(item for item in template_resources(self.pe) if item["type"] == "Microsoft.Network/privateEndpoints")
        index = expr.resolve(endpoint["copy"]["count"], parameters) - 1
        self.assertEqual(expr.resolve(endpoint["name"], parameters, index), "pep-" + name)
        link = endpoint["properties"]["privateLinkServiceConnections"][0]["properties"]
        self.assertEqual(expr.resolve(link, parameters, index), {
            "privateLinkServiceId": parameters["maintenanceStorageId"], "groupIds": ["blob"]})
        self.assertEqual(expr.resolve(self.pe["outputs"]["maintenanceEndpoint"]["value"], parameters), {
            "id": "/mock/Microsoft.Network/privateEndpoints/pep-" + name,
            "privateIps": ["192.0.2.12", "192.0.2.13", "192.0.2.14"]})

    def test_colocated_foundry_archives_have_distinct_metric_alert_names_and_scopes(self):
        audio = 'collectFoundry-audio-eastus2'
        workflow = 'collectFoundry-workflow-eastus2'
        storage = {
            'collectorKeys': [audio, workflow],
            audio: {'location': 'eastus2', 'blobServiceId': '/synthetic/monitoring/audio-blob'},
            workflow: {'location': 'eastus2', 'blobServiceId': '/synthetic/monitoring/workflow-blob'},
        }
        expression = AuditExpression("[variables('auditCollectorMetrics')]", self.monitoring)
        metrics = expression.evaluate({'storage': storage})
        self.assertEqual([(metric['key'], metric['scope']) for metric in metrics], [
            ('audit-foundry-audio-eastus2-blob-availability', storage[audio]['blobServiceId']),
            ('audit-foundry-workflow-eastus2-blob-availability', storage[workflow]['blobServiceId']),
        ])

    def test_zone_group_owns_a_records_and_reads_actual_storage_output_names(self):
        parameters = self.parameters()
        parameters['privateEndpoints'] = {
            'collectPlatform': {'id': '/synthetic/privateEndpoints/chosen-platform-endpoint'},
            'collectDocumentIntelligence': {'id': '/synthetic/privateEndpoints/chosen-document-endpoint'},
            'collectFoundry-creative-westus3': {'id': '/synthetic/privateEndpoints/chosen-extra-endpoint'}}
        parameters['collectorKeys'] = list(parameters['privateEndpoints'])
        parameters['auditStorage']['collectFoundry-creative-westus3'] = {'name': 'auditextra'}
        parameters['references'] = {
            'records[0]':
                {'aRecords': [{'ipv4Address': '10.70.1.12'}, {'ipv4Address': '10.70.1.13'}]},
            'records[1]':
                {'aRecords': [{'ipv4Address': '10.70.1.15'}, {'ipv4Address': '10.70.1.16'}]},
            'records[2]': {'aRecords': [{'ipv4Address': '192.0.2.18'}]}}
        parameters['privateDnsZoneId'] = '/synthetic/privateDnsZones/privatelink.blob.core.windows.net'
        records = AuditExpression('[true()]', self.records)
        record, = [resource for resource in template_resources(self.records)
                   if resource['type'] == 'Microsoft.Network/privateDnsZones/A']
        self.assertEqual([records.resolve(record['name'], parameters, index).rsplit('/', 1)[-1]
                          for index in range(len(parameters['collectorKeys']))],
                         ['auditlocal', 'auditdocument', 'auditextra'])
        rows = records.output_copy('recordRows', parameters)
        expected = {'collectPlatform': ['10.70.1.12', '10.70.1.13'],
                    'collectDocumentIntelligence': ['10.70.1.15', '10.70.1.16'],
                    'collectFoundry-creative-westus3': ['192.0.2.18']}
        self.assertEqual({row['key']: row['addresses'] for row in rows}, expected)
        expression = AuditExpression('[true()]', self.dns)
        parameters['references']['records'] = {'outputs': {'recordRows': {'value': rows}}}
        output = expression.resolve(self.dns['outputs']['recordPrivateIps']['value'], parameters)
        self.assertEqual(output, expected)
        zone_groups, = [resource for resource in template_resources(self.dns)
                        if resource['type'] == 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups']
        count = expression.resolve(zone_groups['copy']['count'], parameters)
        expected_names = ['chosen-platform-endpoint/default', 'chosen-document-endpoint/default', 'chosen-extra-endpoint/default']
        self.assertEqual([expression.resolve(zone_groups['name'], parameters, index) for index in range(count)], expected_names)
        self.assertEqual(expression.output_copy('privateDnsZoneGroupIds', parameters),
                         ['/mock/Microsoft.Network/privateEndpoints/privateDnsZoneGroups/' + name for name in expected_names])
        self.assertEqual([resource['type'] for resource in template_resources(self.dns)],
                         ['Microsoft.Network/privateDnsZones',
                          'Microsoft.Network/privateEndpoints/privateDnsZoneGroups',
                          'Microsoft.Resources/deployments'])

    def test_a_record_reads_wait_for_all_zone_groups_and_never_write_managed_records(self):
        groups, = [resource for resource in template_resources(self.dns)
                   if resource['type'] == 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups']
        reader = next(resource for resource in template_resources(self.dns)
                      if resource['type'] == 'Microsoft.Resources/deployments')
        self.assertEqual(groups['copy']['mode'], 'serial')
        self.assertEqual(groups['copy']['batchSize'], 1)
        self.assertIn(groups['copy']['name'], reader['dependsOn'])
        self.assertEqual(reader['properties']['expressionEvaluationOptions']['scope'], 'inner')
        self.assertTrue(all(resource.get('existing') for resource in template_resources(reader['properties']['template'])))
        self.assertTrue(all(resource.get('existing') for resource in template_resources(self.records)))
        self.assertEqual(set(self.records['parameters']), {'privateDnsZoneId', 'auditStorage', 'collectorKeys'})

    def test_vnet_link_is_a_separate_validated_stage_with_public_nxdomain_fallback(self):
        self.assertEqual(self.link['parameters']['dnsRecordsValidated']['allowedValues'], [True])
        self.assertNotIn('defaultValue', self.link['parameters']['dnsRecordsValidated'])
        self.assertEqual([resource['type'] for resource in self.link['resources']],
                         ['Microsoft.Network/privateDnsZones/virtualNetworkLinks'])
        properties = self.link['resources'][0]['properties']
        self.assertFalse(properties['registrationEnabled'])
        self.assertEqual(properties['resolutionPolicy'], 'NxDomainRedirect')


if __name__ == '__main__': unittest.main()
