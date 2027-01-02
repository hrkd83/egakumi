"""Compile the fixed NSG rules with synthetic addresses; no Azure calls."""
import copy
import json
from ipaddress import ip_address, ip_network
import unittest

from tests.support.bicep_helpers import compile_bicep
from tests.network.test_parameter_ip_ownership import NetworkArmExpression
from tests import REPOSITORY

ROOT = REPOSITORY
GROUPS = ('agw', 'apim', 'pep', 'management', 'portal', 'broker')
MODULES = ('network', 'network-bindings', 'portal-network', 'portal-network-bindings', 'credential-broker-network',
           'pii-network')


class FixedExpression(NetworkArmExpression):
    """Evaluate compiled UDFs with synthetic NIC and public-cloud inputs."""
    def resolve(self, value, parameters):
        if isinstance(value, dict): return {k: self.resolve(v, parameters) for k, v in value.items()}
        if isinstance(value, list): return [self.resolve(v, parameters) for v in value]
        if isinstance(value, str) and value.startswith('[') and value.endswith(']'):
            return FixedExpression(value, self.template, self.cache).evaluate(parameters, 0)
        return value

    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[0] == 'call' and tree[1] == 'reference':
            ips = parameters['referencePrivateIps']
            return {'outputs': {'privateIps': {'value': ips}, 'privateIpsByNic': {'value': [ips]}}}
        if tree[0] == 'call' and tree[1] == 'contains':
            values = [self.evaluate(parameters, index, item, bindings) for item in tree[2]]
            return values[1] in values[0]
        if tree[0] == 'call' and tree[1] == 'environment':
            return {'suffixes': {'storage': 'core.windows.net'},
                    'authentication': {'loginEndpoint': 'https://' + parameters['entraLoginHost'] + '/'}}
        if tree[0] == 'call' and tree[1] == 'split':
            values = [self.evaluate(parameters, index, item, bindings) for item in tree[2]]
            return values[0].split(values[1])
        if tree[0] == 'call' and tree[1] == 'items':
            mapping = self.evaluate(parameters, index, tree[2][0], bindings)
            return [{'key': key, 'value': value} for key, value in sorted(mapping.items())]
        if tree[0] == 'call' and tree[1] == 'or':
            return any(self.evaluate(parameters, index, part, bindings) for part in tree[2])
        return super().evaluate(parameters, index, tree, bindings)


def canonical(p):
    def values(one, many): return [p[one]] if one in p else p[many]
    return {**{k: p[k] for k in ('direction', 'priority', 'access', 'protocol')},
            'sourcePort': p['sourcePortRange'],
            'source': values('sourceAddressPrefix', 'sourceAddressPrefixes'),
            'destination': values('destinationAddressPrefix', 'destinationAddressPrefixes'),
            'destinationPorts': values('destinationPortRange', 'destinationPortRanges')}


class NsgRulePriorityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = json.loads((ROOT / 'infra/modules/network/nsg/core-rules.json').read_text())
        cls.templates = {name: compile_bicep(f'infra/modules/network/{name}.bicep') for name in MODULES}

    def parameters(self, multiple=True, prefix='10.70', *, bastion=False):
        subnets = {'agw': prefix+'.0.0/24', 'pep': prefix+'.1.0/24', 'firewall': prefix+'.2.0/26',
                   'apim': prefix+'.2.64/26', 'management': prefix+'.2.128/26', 'portal': prefix+'.2.192/26',
                   'broker': prefix+'.3.0/26', 'pii': prefix+'.3.64/26'}
        if bastion:
            subnets['bastion'] = prefix+'.4.0/26'
        sets = {k: [prefix+'.1.'+str(i), prefix+'.1.'+str(i+1)] for k, i in
                (('foundry', 4), ('keyVault', 6), ('registry', 8), ('sql', 10),
                 ('auditPlatformBlob', 12), ('auditFoundryBlob', 14), ('apimKeyVault', 16),
                 ('piiLanguage', 4), ('piiReceipts', 18), ('maintenanceBlob', 20))}
        if not multiple: sets = {k: v[:1] for k, v in sets.items()}
        ips = {'apim': prefix+'.2.68', 'portal': prefix+'.2.196', 'management': prefix+'.2.132', 'broker': prefix+'.3.4',
               'firewallPublic': '192.0.2.10', 'appGatewayPublic': '198.51.100.10'}
        return {'config': {'subnetPrefixes': subnets}, 'resourcePrefix': 'test-fixture', 'subnetPrefixes': subnets,
                'location': 'japaneast',
                'gatewayPublicHostName': 'api.example.com', 'portalPublicHostName': 'portal.example.com',
                'nsgNames': {'management': 'nsg-test-fixture-management'},
                'foundryPrivateIps': sets['foundry'], 'keyVaultPrivateIps': sets['keyVault'],
                'languagePrivateIps': sets['piiLanguage'],
                'apimKeyVaultPrivateIps': sets['apimKeyVault'],
                'auditPlatformBlobPrivateIps': sets['auditPlatformBlob'],
                'auditFoundryBlobPrivateIps': sets['auditFoundryBlob'],
                'maintenanceBlobPrivateIps': sets['maintenanceBlob'],
                'managementPrivateIp': ips['management'], 'firewallPublicIpAddress': ips['firewallPublic'],
                'appGatewayPublicIpAddress': ips['appGatewayPublic'], 'apimPrivateIp': ips['apim'],
                'staticIp': ips['portal'], 'portalPrefix': subnets['portal'],
                'brokerPrivateIp': ips['broker'], 'brokerPrefix': subnets['broker'],
                'apimPrefix': subnets['apim'], 'agwPrefix': subnets['agw'], 'managementPrefix': subnets['management'],
                'entraLoginHost': 'login.microsoftonline.com',
                'firewallTlsInspection': {'intermediateCaSecretId': 'synthetic-ca-reference'},
                'existingNetworkSecurityGroupNames': [],
                '__ips': ips, '__sets': sets}

    def resolve(self, module, value, parameters):
        p = copy.deepcopy(parameters)
        if module in ('portal-network', 'credential-broker-network'):
            p['referencePrivateIps'] = p['__sets']['registry' if module == 'portal-network' else 'sql']
        return FixedExpression('[true()]', self.templates[module]).resolve(value, p)

    def test_pii_relay_restricts_ingress_and_both_ends_of_each_pe_connection(self):
        parameters = self.parameters()
        subnet = '203.0.113.64/26'
        parameters['subnetPrefixes']['pii'] = subnet
        sets = parameters['__sets']
        pep = ip_network(parameters['subnetPrefixes']['pep'])
        parameters.update(piiPrefix=subnet, piiPrivateIp='203.0.113.68',
                          creativePrivateIps=[str(pep[24]), str(pep[25])],
                          receiptPrivateIps=sets['piiReceipts'], registryPrivateIps=sets['registry'],
                          keyVaultPrivateIps=sets['keyVault'] + sets['apimKeyVault'])
        resources = self.templates['pii-network']['resources']
        apim = canonical(self.resolve('pii-network', resources['apimOut']['properties'], parameters))
        self.assertEqual(apim['source'], [parameters['apimPrefix']])
        self.assertEqual(apim['destination'], ['203.0.113.68/32'])
        self.assertEqual(apim['destinationPorts'], ['443'])
        destinations = (sets['piiLanguage'] + parameters['creativePrivateIps'], sets['piiReceipts'],
                        sets['keyVault'] + sets['apimKeyVault'], sets['registry'])
        for name, direction in (('pepIn', 'Inbound'), ('piiOut', 'Outbound')):
            resource = resources[name]
            self.assertEqual(self.resolve('pii-network', resource['copy']['count'], parameters), len(destinations))
            expr = FixedExpression(resource['properties'], self.templates['pii-network'])
            for index, ips in enumerate(destinations):
                rule = canonical(expr.evaluate(parameters, index))
                self.assertEqual(rule['direction'], direction)
                self.assertEqual(rule['source'], [subnet])
                self.assertCountEqual(rule['destination'], [ip + '/32' for ip in ips])
                self.assertEqual(rule['destinationPorts'], ['443'])
        resource = self.templates['network']['resources']['piiPlatformRules']
        self.assertNotIn('condition', resource)
        groups = self.resolve('network', "[variables('activeNsgDefinitions')]", parameters)
        pii, = [group for group in groups if group['key'] == 'pii']
        rules = {item['name']: canonical(item['properties']) for item in pii['rules']}
        manifest = json.loads((ROOT / 'infra/modules/network/nsg/pii-rules.json').read_text())['groups']['pii']
        # 初回の固定規則。PE のアドレスを使う許可と末尾の拒否は pii-network で後から適用する。
        expected = {key: item for key, item in manifest.items() if item['access'] == 'Allow'
                    and not any(value.startswith('ips:') for value in item['destination'])}
        self.assertEqual(rules.keys(), expected.keys())
        for name, item in expected.items():
            self.assertEqual(rules[name], {
                **{k: item[k] for k in ('direction', 'priority', 'access', 'protocol', 'sourcePort', 'destinationPorts')},
                'source': self.bind(item['source'], parameters), 'destination': self.bind(item['destination'], parameters)})
        collections = resource['properties']['ruleCollections']
        for group in self.resolve('network', collections, parameters):
            self.assertTrue(group['rules'])
            for rule in group['rules']:
                self.assertEqual(rule['sourceAddresses'], [subnet])

    def test_firewall_ingress_inspects_only_the_app_gateway_backend_hosts(self):
        parameters = self.parameters()
        hosts = {
            'allow-agw-relay-https': 'relay-backend.example.com',
            'allow-agw-portal-https': 'portal-backend.example.com',
        }
        parameters.update(auditBackendHost=hosts['allow-agw-relay-https'],
                          portalBackendHost=hosts['allow-agw-portal-https'])
        group = self.templates['portal-network-bindings']['resources']['ingressRules']
        collection, = group['properties']['ruleCollections']
        rules = self.resolve('portal-network-bindings', collection['rules'], parameters)
        self.assertEqual({rule['name']: rule['targetFqdns'] for rule in rules},
                         {name: [host] for name, host in hosts.items()})
        for rule in rules:
            self.assertEqual(rule['ruleType'], 'ApplicationRule')
            self.assertTrue(rule['terminateTLS'])
            self.assertEqual(rule['protocols'], [{'protocolType': 'Https', 'port': 443}])
            self.assertEqual(rule['sourceAddresses'], [parameters['agwPrefix']])

    def test_aca_firewall_monitor_and_entra_cover_both_aca_subnets(self):
        resource = self.templates['portal-network']['resources']['rules']
        collection, = [c for c in resource['properties']['ruleCollections']
                       if c['name'] == 'portal-azure-monitor']
        for prefix in ('10.40', '10.70'):
            with self.subTest(prefix=prefix):
                parameters = self.parameters(prefix=prefix)
                actual = self.resolve('portal-network', collection, parameters)
                self.assertEqual(resource['properties']['priority'], 350)
                self.assertEqual(actual['priority'], 150)
                self.assertEqual(actual['action'], {'type': 'Allow'})
                self.assertEqual(actual['ruleCollectionType'], 'FirewallPolicyFilterRuleCollection')
                self.assertEqual(len(actual['rules']), 2)
                self.assertEqual({r['name'] for r in actual['rules']},
                                 {'allow-aca-monitor', 'allow-aca-entra'})
                observed = set()
                for rule in actual['rules']:
                    self.assertEqual(rule['ruleType'], 'NetworkRule')
                    self.assertNotIn('destinationFqdns', rule)
                    observed.update((source, destination, protocol, port)
                                    for source in rule['sourceAddresses']
                                    for destination in rule['destinationAddresses']
                                    for protocol in rule['ipProtocols']
                                    for port in rule['destinationPorts'])
                expected = {(source, tag, 'TCP', '443') for source in (parameters['portalPrefix'], parameters['brokerPrefix'])
                            for tag in ('AzureMonitor', 'AzureActiveDirectory')}
                self.assertEqual(observed, expected)

    def test_management_aca_dev_firewall_allow_is_constant_and_region_scoped(self):
        resource = self.templates['network']['resources']['egressRules']
        self.assertNotIn('condition', resource)
        self.assertEqual(resource['properties']['priority'], 400)
        for location, host in (('japaneast', 'japaneast.azurecontainerapps.dev'),
                               ('Japan East', 'japaneast.azurecontainerapps.dev'),
                               ('EAST US 2', 'eastus2.azurecontainerapps.dev')):
            for prefix in ('10.40', '10.70'):
                with self.subTest(location=location, prefix=prefix):
                    parameters = {**self.parameters(prefix=prefix), 'location': location}
                    collections = self.resolve('network', resource['properties']['ruleCollections'], parameters)
                    collection, = [item for item in collections if item['name'] == 'allow-management-egress']
                    self.assertEqual(collection['priority'], 210)
                    self.assertEqual(collection['action'], {'type': 'Allow'})
                    actual, = [rule for rule in collection['rules'] if rule['name'] == 'allow-management-aca-dev-https']
                    self.assertEqual(actual, {
                        'name': 'allow-management-aca-dev-https',
                        'ruleType': 'ApplicationRule',
                        'sourceAddresses': [parameters['subnetPrefixes']['management']],
                        'protocols': [{'protocolType': 'Https', 'port': 443}],
                        'targetFqdns': [host], 'terminateTLS': False})

    def _application_rule_tuples(self, rules, purposes, sources):
        self.assertEqual(len(rules), len(purposes))
        self.assertEqual({r['name'] for r in rules}, set(purposes))
        observed = set()
        for rule in rules:
            self.assertNotIn('condition', rule)
            self.assertEqual(rule['ruleType'], 'ApplicationRule')
            self.assertEqual(rule['sourceAddresses'], sources[rule['name']])
            self.assertEqual(rule['protocols'], [{'protocolType': 'Https', 'port': 443}])
            self.assertIs(rule['terminateTLS'], False)
            self.assertEqual(rule['targetFqdns'], purposes[rule['name']])
            observed.update((address, destination, protocol['protocolType'], protocol['port'],
                             rule['terminateTLS'])
                            for address in rule['sourceAddresses']
                            for destination in rule['targetFqdns']
                            for protocol in rule['protocols'])
        return observed

    def test_aca_firewall_platform_rules_cover_only_required_hosts_in_both_subnets(self):
        resource = self.templates['portal-network']['resources']['rules']
        self.assertNotIn('condition', resource)
        self.assertEqual(resource['properties']['priority'], 350)
        collection, = [c for c in resource['properties']['ruleCollections']
                       if c['name'] == 'portal-platform-and-probe']
        for prefix in ('10.40', '10.70'):
            with self.subTest(prefix=prefix):
                parameters = self.parameters(prefix=prefix)
                actual = self.resolve('portal-network', collection, parameters)
                self.assertEqual(actual['priority'], 200)
                self.assertEqual(actual['action'], {'type': 'Allow'})
                self.assertEqual(actual['ruleCollectionType'], 'FirewallPolicyFilterRuleCollection')
                login_host = parameters['entraLoginHost']
                purposes = {
                    'allow-aca-mcr': ['mcr.microsoft.com', '*.data.mcr.microsoft.com'],
                    'allow-aca-platform-packages': ['packages.aks.azure.com', 'acs-mirror.azureedge.net'],
                    'allow-aca-managed-identity': [
                        '*.identity.azure.net', login_host, '*.' + login_host,
                        '*.login.microsoft.com', 'login.microsoft.com'],
                }
                sources = {name: [parameters['portalPrefix'], parameters['brokerPrefix']] for name in purposes}
                self._application_rule_tuples(actual['rules'], purposes, sources)

    def test_audit_aca_firewall_platform_dependencies_are_available_before_ip_bindings(self):
        parameters = self.parameters()
        audit_prefix = '203.0.113.192/26'
        index_prefix = '203.0.113.32/27'
        parameters['subnetPrefixes']['relay'] = audit_prefix
        parameters['subnetPrefixes']['index'] = index_prefix
        resource = self.templates['network']['resources']['auditPlatformRules']
        self.assertTrue(self.resolve('network', resource['condition'], parameters))
        collections = self.resolve('network', resource['properties']['ruleCollections'], parameters)
        platform, apps = [collection['rules'] for collection in collections]
        self.assertEqual({tag for rule in platform for tag in rule['destinationAddresses']},
                         {'AzureMonitor', 'AzureActiveDirectory'})
        self.assertTrue(any('mcr.microsoft.com' in rule['targetFqdns'] for rule in apps))
        self.assertTrue(all(rule['sourceAddresses'] == [audit_prefix, index_prefix] for rule in [*platform, *apps]))

    def test_audit_relay_and_indexer_have_separate_private_routes(self):
        parameters = self.parameters()
        parameters['subnetPrefixes']['relay'] = '203.0.113.192/26'
        parameters['subnetPrefixes']['index'] = '203.0.113.32/27'
        parameters.update(auditPrivateIp='203.0.113.196', eventHubPrivateIps=['192.0.2.16'])
        rules = {1: {}, 6: {}, 7: {}}
        for module, variable in (
            ('network', 'staticNsgRules'),
            ('network-bindings', 'dynamicRules'),
            ('network-bindings', 'terminalRules'),
        ):
            entries = self.resolve(module, "[variables('" + variable + "')]", parameters)
            for entry in entries:
                if entry['nsgIndex'] in rules:
                    rule = entry['rule']
                    rules[entry['nsgIndex']][rule['name']] = canonical(rule['properties'])
        business_ports = [rule for rule in rules[1].values() if rule['direction'] == 'Inbound'
                          and rule['access'] == 'Allow' and rule['destinationPorts'] == ['443']]
        self.assertEqual([rule['source'] for rule in business_ports], [['203.0.113.192/26']])
        self.assertTrue(any(rule['direction'] == 'Inbound' and rule['access'] == 'Deny'
                            and rule['source'] == ['*'] for rule in rules[1].values()))
        self.assertEqual(rules[6]['allow-apim-https-egress']['destination'], [parameters['apimPrivateIp']+'/32'])
        self.assertEqual(rules[6]['allow-event-hubs-https-egress']['destination'], ['192.0.2.16/32'])
        self.assertNotIn('allow-audit-platform-blob-https-egress', rules[6])
        index = rules[7]
        self.assertEqual(index['allow-aca-internal-egress']['destination'], ['203.0.113.32/27'])
        self.assertEqual(index['allow-audit-platform-blob-https-egress']['destination'],
                         [address+'/32' for address in parameters['auditPlatformBlobPrivateIps']])
        self.assertFalse({'allow-apim-https-egress', 'allow-event-hubs-https-egress',
                          'allow-firewall-https-ingress'} & index.keys())
        parameters.update(auditIndexPrefix='203.0.113.32/27', auditPrefix='203.0.113.192/26')
        index_egress = self.templates['portal-network']['resources']['auditIndexOutboundDeny']
        self.assertTrue(self.resolve('portal-network', index_egress['condition'], parameters))
        self.assertEqual(canonical(self.resolve('portal-network', index_egress['properties'], parameters)), {
            'access': 'Deny', 'direction': 'Outbound', 'priority': 4096, 'protocol': '*',
            'sourcePort': '*', 'source': ['*'], 'destination': ['*'], 'destinationPorts': ['*'],
        })
        definitions = self.resolve('network', "[variables('routeTableDefinitions')]", parameters)
        routes = self.resolve('network', "[variables('initialRoutes')]", parameters)
        index_table = definitions.index({'key': 'index', 'suffix': 'index'})
        self.assertEqual([route for route in routes if route['tableIndex'] == index_table],
                         [{'tableIndex': index_table, 'name': 'default-egress',
                           'prefix': '0.0.0.0/0', 'nextHopType': 'VirtualAppliance'}])

    def test_aca_firewall_arm_allows_only_broker(self):
        resource = self.templates['credential-broker-network']['resources']['rules']
        self.assertNotIn('condition', resource)
        self.assertEqual(resource['properties']['priority'], 360)
        collection, = [c for c in resource['properties']['ruleCollections']
                       if c['name'] == 'credential-broker-azure']
        for prefix in ('10.40', '10.70'):
            with self.subTest(prefix=prefix):
                parameters = self.parameters(prefix=prefix)
                actual = self.resolve('credential-broker-network', collection, parameters)
                self.assertEqual(actual['priority'], 200)
                self.assertEqual(actual['action'], {'type': 'Allow'})
                self.assertEqual(actual['ruleCollectionType'], 'FirewallPolicyFilterRuleCollection')
                purposes = {
                    'allow-aca-entra-login': ['login.microsoftonline.com'],
                    'allow-broker-arm': ['management.azure.com'],
                }
                self._application_rule_tuples(actual['rules'], purposes, {
                    'allow-aca-entra-login': [parameters['portalPrefix'], parameters['brokerPrefix']],
                    'allow-broker-arm': [parameters['brokerPrefix']],
                })
                nsgs = self.compiled_rules(parameters)
                broker_arm = canonical(nsgs['broker']['allow-arm-https-egress'])
                self.assertEqual(broker_arm['source'], [parameters['brokerPrefix']])
                self.assertEqual(broker_arm['destination'], ['AzureResourceManager'])
                self.assertFalse(any('AzureResourceManager' in canonical(rule)['destination']
                                     for rule in nsgs['portal'].values()))

    def compiled_rules(self, parameters):
        result = {g: {} for g in GROUPS}
        for module, variable in (('network', 'staticNsgRules'), ('network-bindings', 'dynamicRules'),
                                 ('network-bindings', 'terminalRules')):
            for e in self.resolve(module, "[variables('"+variable+"')]", parameters):
                # PII の規則は専用カタログで定義し、別途その経路と照合する。
                g = (*GROUPS, 'pii')[e['nsgIndex']]
                if g == 'pii':
                    continue
                r = e['rule']
                self.assertNotIn(r['name'], result[g]); result[g][r['name']] = r['properties']
        additional = (
            ('portal-network', 'registryIn', 'pep', 'allow-portal-broker-acr-https-ingress'),
            ('portal-network', 'portalRegistryOut', 'portal', 'allow-acr-https-egress'),
            ('portal-network', 'brokerRegistryOut', 'broker', 'allow-acr-https-egress'),
            ('portal-network-bindings', 'appgwPortalOut', 'agw', 'allow-portal-https-egress'),
            ('credential-broker-network', 'sqlIn', 'pep', 'allow-portal-broker-sql-1433-ingress'),
            ('credential-broker-network', 'managementSqlIn', 'pep', 'allow-management-sql-1433-ingress'),
            ('credential-broker-network', 'brokerOut', 'apim', 'allow-broker-https-egress'),
            ('credential-broker-network', 'portalSqlOut', 'portal', 'allow-sql-1433-egress'),
            ('credential-broker-network', 'brokerSqlOut', 'broker', 'allow-sql-1433-egress'),
            ('credential-broker-network', 'managementSqlOut', 'management', 'allow-sql-1433-egress'),
            ('credential-broker-network', 'portalIngressDeny', 'portal', 'deny-any-ingress'),
            ('credential-broker-network', 'portalEgressDeny', 'portal', 'deny-any-egress'),
            ('credential-broker-network', 'brokerIngressDeny', 'broker', 'deny-any-ingress'),
            ('credential-broker-network', 'brokerEgressDeny', 'broker', 'deny-any-egress'))
        for m, symbol, g, name in additional:
            item = self.templates[m]['resources'][symbol]
            self.assertNotIn('condition', item, (m, symbol)); self.assertNotIn(name, result[g])
            result[g][name] = self.resolve(m, item['properties'], parameters)
        parent = 'network-bindings'
        module = self.templates[parent]['resources']['managementRdp']
        if self.resolve(parent, module['condition'], parameters):
            nested = module['properties']['template']
            nested_parameters = {
                name: self.resolve(parent, value['value'], parameters)
                for name, value in module['properties']['parameters'].items()
            }
            resources = nested['resources']
            nodes = resources.values() if isinstance(resources, dict) else resources
            rule, = (node for node in nodes if not node.get('existing'))
            resolve = FixedExpression('[true()]', nested).resolve
            nsg_name, rule_name = resolve(rule['name'], nested_parameters).split('/')
            self.assertEqual(nsg_name, parameters['nsgNames']['management'])
            self.assertNotIn(rule_name, result['management'])
            result['management'][rule_name] = resolve(rule['properties'], nested_parameters)
        return result

    def bind(self, tokens, p):
        result = []
        for token in tokens:
            kind, value = token.split(':', 1)
            if kind == 'subnet': result.append(p['subnetPrefixes'][value])
            elif kind == 'ip': result.append(p['__ips'][value]+'/32')
            elif kind == 'ips': result.extend(ip+'/32' for ip in p['__sets'][value])
            elif kind == 'cidrs' and value == 'rdpSources':
                result.extend([p['subnetPrefixes']['bastion']] if 'bastion' in p['subnetPrefixes']
                              else p.get('rdpSourceCidrs', []))
            elif kind in ('tag', 'literal'): result.append(value)
            elif kind == 'regional-tag': result.append(value + '.' + p['location'])
            else: self.fail('Unknown fixed token: '+token)
        return result

    def test_contract_has_unique_priorities_and_expected_terminal_denials(self):
        self.assertEqual(set(self.contract['groups']), set(GROUPS))
        design_ids = set()
        for group, definition in self.contract['groups'].items():
            priorities = set()
            terminal_directions = set()
            for name, rule in definition['rules'].items():
                self.assertNotIn(rule['designRecordId'], design_ids)
                design_ids.add(rule['designRecordId'])
                identity = rule['direction'], rule['priority']
                self.assertNotIn(identity, priorities)
                priorities.add(identity)
                if rule['access'] == 'Deny':
                    terminal_directions.add(rule['direction'])
                    self.assertEqual(rule['priority'], 4096)
                    suffix = 'ingress' if rule['direction'] == 'Inbound' else 'egress'
                    self.assertEqual(name, 'deny-any-' + suffix)
                else:
                    self.assertLess(rule['priority'], 4096)
            expected = {'Inbound'} if group in ('agw', 'pep') else {'Inbound', 'Outbound'}
            self.assertEqual(terminal_directions, expected, group)

    def test_compiled_tuples_match_fixed_manifest_with_single_and_multiple_ips(self):
        for multiple, prefix in ((False, '10.70'), (True, '10.80')):
            for bastion in (False, True):
                p = self.parameters(multiple, prefix, bastion=bastion)
                for g, rules in self.compiled_rules(p).items():
                    manifest = dict(self.contract['groups'][g]['rules'])
                    if g == 'pep' and 'inspection' not in p['subnetPrefixes']:
                        del manifest['allow-inspection-https-ingress']
                    if g == 'management' and not bastion:
                        del manifest['allow-rdp-ingress']
                    self.assertEqual(set(rules), set(manifest), g)
                    for name, properties in rules.items():
                        r = manifest[name]
                        expected = {**{k: r[k] for k in ('direction', 'priority', 'access', 'protocol', 'sourcePort', 'destinationPorts')},
                                    'source': self.bind(r['source'], p), 'destination': self.bind(r['destination'], p)}
                        with self.subTest(group=g, rule=name, multiple=multiple, bastion=bastion):
                            self.assertEqual(canonical(properties), expected)

    def test_management_rdp_uses_only_the_chosen_source_and_vm_ip(self):
        name = 'allow-rdp-ingress'
        parameters = self.parameters(bastion=True)
        rules = self.compiled_rules(parameters)['management']
        self.assertEqual(canonical(rules[name]), {
            'direction': 'Inbound', 'priority': 210, 'access': 'Allow', 'protocol': 'Tcp',
            'sourcePort': '*', 'source': [parameters['subnetPrefixes']['bastion']],
            'destination': [parameters['managementPrivateIp'] + '/32'], 'destinationPorts': ['3389'],
        })
        self.assertLess(rules[name]['priority'], rules['deny-any-ingress']['priority'])
        self.assertNotIn(name, self.compiled_rules(self.parameters())['management'])
        private = {**self.parameters(), 'rdpSourceCidrs': ['192.0.2.2/32', '198.51.100.1/32']}
        private_rdp = canonical(self.compiled_rules(private)['management'][name])
        self.assertEqual(private_rdp['source'], private['rdpSourceCidrs'])
        self.assertEqual(private_rdp['destination'], [private['managementPrivateIp'] + '/32'])
        self.assertEqual(private_rdp['destinationPorts'], ['3389'])
        bastion = self.templates['network']['resources']['bastionNsg']
        bastion_rules = {rule['name']: canonical(rule['properties']) for rule in
                         self.resolve('network', bastion['properties']['securityRules'], parameters)}
        self.assertEqual(bastion_rules['allow-management-egress'], {
            'direction': 'Outbound', 'priority': 100, 'access': 'Allow', 'protocol': 'Tcp',
            'sourcePort': '*', 'source': ['*'], 'destination': ['VirtualNetwork'],
            'destinationPorts': ['22', '3389'],
        })
        self.assertEqual(bastion_rules['allow-bastion-communication-egress']['destination'], ['VirtualNetwork'])
        self.assertEqual(bastion_rules['allow-bastion-communication-egress']['destinationPorts'], ['8080', '5701'])

    def test_build_subnet_denies_inbound_and_has_own_package_and_registry_paths(self):
        parameters = self.parameters()
        build = '203.0.113.32/27'
        parameters['subnetPrefixes']['build'] = build
        groups = self.resolve('network', "[variables('activeNsgDefinitions')]", parameters)
        group, = [item for item in groups if item['key'] == 'build']
        rules = {rule['name']: canonical(rule['properties']) for rule in group['rules']}
        self.assertEqual([rule for rule in rules.values() if rule['direction'] == 'Inbound'],
                         [{'direction': 'Inbound', 'access': 'Deny', 'priority': 4096, 'protocol': '*',
                           'sourcePort': '*', 'source': ['*'], 'destination': ['*'], 'destinationPorts': ['*']}])
        self.assertEqual(rules['allow-internet-egress']['source'], [build])
        self.assertEqual(rules['allow-internet-egress']['destination'], ['Internet'])
        self.assertEqual(rules['allow-internet-egress']['destinationPorts'], ['80', '443'])
        self.assertEqual(rules['deny-any-egress']['priority'], 4096)
        parameters.update(buildPrefix=build)
        registry = self.templates['portal-network']['resources']
        for name in ('buildRegistryIn', 'buildRegistryOut'):
            rule = canonical(self.resolve('portal-network', registry[name]['properties'], parameters))
            self.assertEqual(rule['source'], [build])
            self.assertEqual(rule['destination'], [address + '/32' for address in parameters['__sets']['registry']])
            self.assertEqual(rule['destinationPorts'], ['443'])
        egress = self.templates['network']['resources']['egressRules']['properties']['ruleCollections']
        collections = self.resolve('network', egress, parameters)
        build_rules, = [item['rules'] for item in collections if item['name'] == 'allow-build-egress']
        self.assertTrue(all(rule['sourceAddresses'] == [build] for rule in build_rules))
        destinations = {host for rule in build_rules for host in rule['targetFqdns']}
        self.assertTrue({'archive.ubuntu.com', 'pypi.org', 'registry-1.docker.io', 'registry.npmjs.org',
                         'cdn.powershellgallery.com'} <= destinations)

    def test_windows_management_platform_has_exact_licensing_and_installer_routes(self):
        parameters = self.parameters()
        network = self.templates['network']['resources']
        management = parameters['subnetPrefixes']['management']
        platform = self.resolve('network', network['platformRules']['properties']['ruleCollections'], parameters)
        rules, = [item['rules'] for item in platform if item['name'] == 'allow-management-platform']
        self.assertEqual({tag for rule in rules for tag in rule.get('destinationAddresses', [])},
                         {'AzureActiveDirectory', 'AzureResourceManager', 'AzureMonitor'})
        kms, = [rule for rule in rules if rule['destinationPorts'] == ['1688']]
        self.assertEqual(kms['destinationFqdns'], ['azkms.core.windows.net'])
        self.assertEqual(kms['sourceAddresses'], [management])
        compiled = self.compiled_rules(parameters)['management']
        self.assertEqual(canonical(compiled['allow-kms-egress'])['destination'], ['AzureCloud'])
        egress = self.resolve('network', network['egressRules']['properties']['ruleCollections'], parameters)
        rules, = [item['rules'] for item in egress if item['name'] == 'allow-management-egress']
        installer, = [rule for rule in rules if rule['name'] == 'allow-management-azure-cli-installer']
        updates, = [rule for rule in rules if rule['name'] == 'allow-management-windows-update']
        self.assertEqual(installer['targetFqdns'], ['aka.ms', 'azcliprod.blob.core.windows.net'])
        self.assertEqual(updates['fqdnTags'], ['WindowsUpdate'])
        self.assertEqual(installer['sourceAddresses'], [management])
        self.assertEqual(updates['sourceAddresses'], [management])

    def test_management_tooling_egress_is_limited_to_vm_ip_and_exact_https_hosts(self):
        group = self.templates['network-bindings']['resources']['managementToolingRules']
        for prefix in ('10.40', '10.70'):
            with self.subTest(prefix=prefix):
                parameters = self.parameters(prefix=prefix)
                parameters['firewallPolicyName'] = 'afwp-test-fixture'
                self.assertEqual(self.resolve('network-bindings', group['name'], parameters),
                                 'afwp-test-fixture/rcg-management-tooling')
                self.assertEqual(self.resolve('network-bindings', group['properties'], parameters), {
                    'priority': 410,
                    'ruleCollections': [{
                        'name': 'allow-management-tooling',
                        'priority': 100,
                        'ruleCollectionType': 'FirewallPolicyFilterRuleCollection',
                        'action': {'type': 'Allow'},
                        'rules': [{
                            'name': 'allow-management-tooling-https',
                            'ruleType': 'ApplicationRule',
                            'sourceAddresses': [parameters['managementPrivateIp'] + '/32'],
                            'protocols': [{'protocolType': 'Https', 'port': 443}],
                            'targetFqdns': [
                                'github.com', 'release-assets.githubusercontent.com',
                                'www.python.org', 'files.pythonhosted.org',
                                'download.visualstudio.microsoft.com', 'download.microsoft.com',
                            ],
                            'terminateTLS': False,
                        }],
                    }],
                })

    def test_apim_load_balancer_health_probes_use_documented_tcp_ports(self):
        rules = self.compiled_rules(self.parameters())['apim']
        probe = canonical(rules['allow-azure-load-balancer-ingress'])
        self.assertEqual(probe, {
            'direction': 'Inbound', 'priority': 323, 'access': 'Allow', 'protocol': 'Tcp',
            'sourcePort': '*', 'source': ['AzureLoadBalancer'], 'destination': ['*'],
            'destinationPorts': ['6390', '6391'],
        })

    def test_broker_listener_and_vnet_accept_only_apim_and_aca_platform_paths(self):
        parameters = self.parameters()
        rules = self.compiled_rules(parameters)
        subnet = parameters['subnetPrefixes']
        broker = [canonical(rule) for rule in rules['broker'].values()]
        inbound = {(tuple(rule['source']), tuple(rule['destinationPorts'])) for rule in broker
                   if rule['direction'] == 'Inbound' and rule['access'] == 'Allow'}
        self.assertEqual(inbound, {
            ((subnet['apim'],), ('443', '31443')),
            (('AzureLoadBalancer',), ('30000-32767',)),
            ((subnet['broker'],), ('*',)),
        })
        self.assertEqual(canonical(rules['apim']['allow-broker-https-egress'])['destination'],
                         [parameters['__ips']['broker'] + '/32'])
        portal_ingress = [canonical(rule) for rule in rules['portal'].values() if rule['direction'] == 'Inbound']
        self.assertFalse(any(subnet['apim'] in rule['source'] for rule in portal_ingress))
        self.assertTrue(all(subnet['portal'] not in rule['destination'] for rule in broker if rule['direction'] == 'Outbound'))

    def test_private_vault_routes_match_the_runtime_and_maintenance_boundaries(self):
        parameters = self.parameters()
        compiled = self.compiled_rules(parameters)
        ips = parameters['__sets']
        apim_vault = {f'{ip}/32' for ip in ips['apimKeyVault']}
        business_vault = {f'{ip}/32' for ip in ips['keyVault']}
        def destination(group, name):
            return set(canonical(compiled[group][name])['destination'])
        self.assertEqual(destination('apim', 'allow-key-vault-https-egress'), apim_vault)
        self.assertEqual(destination('pep', 'allow-apim-key-vault-https-ingress'), apim_vault)
        self.assertEqual(destination('broker', 'allow-apim-key-vault-https-egress'), apim_vault)
        self.assertEqual(destination('pep', 'allow-broker-apim-key-vault-https-ingress'), apim_vault)
        self.assertEqual(destination('broker', 'allow-key-vault-https-egress'), business_vault)
        self.assertEqual(destination('management', 'allow-key-vault-https-egress'), business_vault | apim_vault)
        self.assertEqual(destination('pep', 'allow-management-key-vault-https-ingress'), business_vault | apim_vault)
        for group in ('agw', 'portal'):
            for rule in compiled[group].values():
                if rule['access'] == 'Allow' and rule['direction'] == 'Outbound':
                    self.assertTrue(apim_vault.isdisjoint(canonical(rule)['destination']))
                    if group == 'agw':
                        self.assertTrue(business_vault.isdisjoint(canonical(rule)['destination']))

        for rule in map(canonical, compiled['pep'].values()):
            if rule['direction'] == 'Inbound' and rule['access'] == 'Allow' and business_vault.intersection(rule['destination']):
                self.assertNotIn(parameters['subnetPrefixes']['agw'], rule['source'])

        subnets = self.resolve('network', self.templates['network']['resources']['vnet']['properties']['subnets'],
                               parameters)
        vault_service_subnets = [item['name'] for item in subnets if {'service': 'Microsoft.KeyVault'}
                                 in item['properties'].get('serviceEndpoints', [])]
        self.assertEqual(vault_service_subnets, ['ApiManagementSubnet'])

    def test_public_listener_ingress_and_portal_callback_use_distinct_sources(self):
        parameters = self.parameters()
        rules = self.compiled_rules(parameters)['agw']
        for suffix in ('http', 'https'):
            self.assertEqual(canonical(rules[f'allow-client-{suffix}-ingress'])['source'], ['0.0.0.0/0'])
        firewall_ingress = canonical(rules['allow-firewall-public-https-ingress'])
        self.assertEqual(firewall_ingress['source'], [parameters['__ips']['firewallPublic'] + '/32'])
        self.assertEqual(firewall_ingress['destinationPorts'], ['443'])

    def test_windows_host_time_has_no_network_time_allow_and_apim_keeps_internet_ntp(self):
        p = self.parameters(); actual = self.compiled_rules(p)
        management = actual['management']
        self.assertNotIn('allow-time-sync-egress', management)
        for name, properties in management.items():
            rule = canonical(properties)
            if rule['direction'] == 'Outbound' and rule['access'] == 'Allow':
                self.assertEqual(rule['protocol'], 'Tcp', name)
        deny = canonical(management['deny-any-egress'])
        self.assertEqual({key: deny[key] for key in ('priority', 'direction', 'access', 'protocol',
                                                   'source', 'destination', 'destinationPorts')}, {
            'priority': 4096, 'direction': 'Outbound', 'access': 'Deny', 'protocol': '*',
            'source': ['*'], 'destination': ['*'], 'destinationPorts': ['*'],
        })
        ntp = canonical(actual['apim']['allow-time-sync-egress'])
        self.assertEqual({key: ntp[key] for key in ('priority', 'direction', 'access', 'protocol',
                                                  'source', 'destination', 'destinationPorts')}, {
            'priority': 328, 'direction': 'Outbound', 'access': 'Allow', 'protocol': 'Udp',
            'source': [p['subnetPrefixes']['apim']], 'destination': ['Internet'], 'destinationPorts': ['123'],
        })

    def test_portal_allows_runtime_dependencies_and_denies_other_flows(self):
        parameters = self.parameters()
        compiled = self.compiled_rules(parameters)
        public_ip = '203.0.113.10'
        app_gateway_public_ip = parameters['__ips']['appGatewayPublic']
        load_balancer_ip = '192.0.2.10'
        service_tags = {'Internet': {public_ip, app_gateway_public_ip}, 'AzureLoadBalancer': {load_balancer_ip}}
        aca = parameters['__ips']['portal']
        other_replica = str(ip_address(aca) + 1)
        firewall = str(ip_network(parameters['subnetPrefixes']['firewall'])[4])
        other_subnet = str(ip_network(parameters['subnetPrefixes']['agw'])[4])
        management = parameters['managementPrivateIp']

        def matches_address(address, prefixes):
            for prefix in prefixes:
                if prefix == '*' or address in service_tags.get(prefix, set()):
                    return True
                if '/' in prefix and ip_address(address) in ip_network(prefix):
                    return True
            return False

        def matches_port(port, ranges):
            for limits in ranges:
                if limits == '*':
                    return True
                first, _, last = limits.partition('-')
                if int(first) <= port <= int(last or first):
                    return True
            return False

        portal_cases = (
            ('Inbound', 'Tcp', firewall, aca, 443, 'Allow'),
            ('Inbound', 'Tcp', firewall, aca, 31443, 'Allow'),
            ('Inbound', 'Tcp', parameters['apimPrivateIp'], aca, 443, 'Deny'),
            ('Inbound', 'Tcp', management, aca, 443, 'Deny'),
            ('Inbound', 'Tcp', management, aca, 31443, 'Deny'),
            ('Inbound', 'Tcp', load_balancer_ip, aca, 32123, 'Allow'),
            ('Inbound', 'Tcp', load_balancer_ip, aca, 1433, 'Deny'),
            ('Inbound', 'Tcp', other_subnet, aca, 443, 'Deny'),
            ('Inbound', 'Udp', other_replica, aca, 8080, 'Allow'),
            ('Outbound', 'Udp', aca, other_replica, 8080, 'Allow'),
            ('Outbound', 'Tcp', aca, parameters['__sets']['keyVault'][1], 443, 'Allow'),
            ('Outbound', 'Tcp', aca, parameters['__sets']['registry'][1], 443, 'Allow'),
            ('Outbound', 'Tcp', aca, parameters['__sets']['sql'][1], 1433, 'Allow'),
            ('Outbound', 'Tcp', aca, parameters['__sets']['sql'][1], 443, 'Deny'),
            ('Outbound', 'Tcp', aca, other_subnet, 443, 'Deny'),
            ('Outbound', 'Tcp', aca, public_ip, 443, 'Allow'),
            ('Outbound', 'Tcp', aca, public_ip, 80, 'Deny'),
            ('Outbound', 'Udp', aca, public_ip, 443, 'Deny'),
        )
        management_cases = (
            ('Outbound', 'Tcp', management, aca, 443, 'Deny'),
            ('Outbound', 'Tcp', management, aca, 31443, 'Deny'),
            ('Outbound', 'Tcp', management, app_gateway_public_ip, 443, 'Allow'),
        )
        for group, cases in (('portal', portal_cases), ('management', management_cases)):
            rules = sorted((canonical(rule) for rule in compiled[group].values()),
                           key=lambda rule: rule['priority'])
            for direction, protocol, source, destination, port, allowed in cases:
                with self.subTest(group=group, direction=direction, protocol=protocol, source=source,
                                  destination=destination, port=port):
                    matching = next(rule for rule in rules if rule['direction'] == direction
                                    and rule['protocol'] in (protocol, '*')
                                    and matches_address(source, rule['source'])
                                    and matches_address(destination, rule['destination'])
                                    and matches_port(port, rule['destinationPorts']))
                    self.assertEqual(matching['access'], allowed)

    def test_defaults_parent_preservation_and_fixed_dns_are_maintained(self):
        p = self.parameters(); network = self.templates['network']; actual = self.compiled_rules(p)
        for g, directions in (('agw', ('Outbound',)), ('pep', ('Outbound',))):
            self.assertFalse(any(r['access']=='Deny' and r['direction'] in directions for r in actual[g].values()))
        names = self.resolve('network', "[variables('nsgResourceNames')]", p)
        expected = ['nsg-test-fixture-'+self.contract['groups'][g]['suffix'] for g in GROUPS]
        self.assertEqual(names, [*expected, 'nsg-test-fixture-pii'])
        p['existingNetworkSecurityGroupNames'] = names
        self.assertEqual(self.resolve('network', "[variables('newNsgResourceNames')]", p), [])
        self.assertEqual(network['resources']['createdNsgs']['properties'], {})
        self.assertEqual(network['resources']['nsgTagUpdates']['type'], 'Microsoft.Resources/tags')
        p['config'].update(dnsServers=['192.0.2.53'], firewall={'dnsServers': ['192.0.2.54']},
                           generatedIdpsPrivateRanges=['192.0.2.0/24'])
        self.assertEqual(self.resolve('network', network['resources']['vnet']['properties']['dhcpOptions'], p), {'dnsServers': []})
        firewall_dns = network['resources']['initialFirewallPolicy']['properties']['dnsSettings']
        self.assertEqual(self.resolve('network', firewall_dns, p), {'enableProxy': True, 'servers': []})
        for m in MODULES:
            self.assertFalse(any(r['type'].endswith('/defaultSecurityRules') for r in self.templates[m]['resources'].values()))


if __name__ == '__main__': unittest.main()
