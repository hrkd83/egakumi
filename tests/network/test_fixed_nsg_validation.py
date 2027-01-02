"""Exercise NSG verification and discovery with synthetic ARM resources."""
from __future__ import annotations

import copy
import ipaddress
from ipaddress import ip_network
import unittest
from uuid import UUID
from tests import REPOSITORY

ROOT = REPOSITORY
from deployment.helpers import fixed_nsg as nsg
from deployment.helpers.foundry_accounts import AI_ACCOUNT_SUFFIXES, DOCUMENT_ACCOUNT_KEY, FOUNDRY_ACCOUNT_KEYS, ai_account_name
from deployment.helpers.log_privacy import audit_storage_account_name, foundry_audit_collectors


PORTAL_TERMINAL_STAGE_RULES = {
    'allow-aca-internal-ingress',
    'allow-firewall-routed-public-https-egress',
    'deny-any-ingress',
    'deny-any-egress',
}


def fixture_config():
    return {'subscriptionId': '11111111-1111-4111-8111-111111111111', 'productName': 'fixture',
            'environmentName': 'test', 'resourceStem': 'test-fixture', 'location': 'japaneast',
            'documentIntelligenceLocation': 'eastus2', 'foundryLocations': dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, 'eastus2'),
            'services': {'apimInstanceId': 'abc123'},
            'resourceGroupNames': {k: 'rg-test-fixture-'+k for k in ('nw', 'svc', 'maint', 'monitor')},
            'network': {'subnetPrefixes': {'agw': '10.70.0.0/24', 'pep': '10.70.1.0/24',
                        'firewall': '10.70.2.0/26', 'apim': '10.70.2.64/26',
                        'management': '10.70.2.128/26', 'portal': '10.70.2.192/26',
                        'broker': '203.0.113.0/26'}}}


def fixture_bindings(config):
    bindings = {'subnets': copy.deepcopy(config['network']['subnetPrefixes']),
            'location': config['location'],
            'ips': {'apim': '10.70.2.68', 'portal': '10.70.2.196', 'management': '10.70.2.132',
                    'broker': str(ip_network(config['network']['subnetPrefixes']['broker'])[4]),
                    'firewallPublic': '192.0.2.10', 'appGatewayPublic': '198.51.100.10'},
            'ipSets': {'foundry': ['10.70.1.4', '10.70.1.5'], 'keyVault': ['10.70.1.6', '10.70.1.7'],
                       'registry': ['10.70.1.8', '10.70.1.9'], 'sql': ['10.70.1.10', '10.70.1.11'],
                       'auditPlatformBlob': ['10.70.1.12', '10.70.1.13'],
                       'auditFoundryBlob': ['10.70.1.14', '10.70.1.15'],
                       'maintenanceBlob': [str(ip_network(config['network']['subnetPrefixes']['pep'])[offset])
                                           for offset in (44, 45)],
                       'apimKeyVault': [str(ip_network(config['network']['subnetPrefixes']['pep'])[offset])
                                        for offset in (20, 21)]}}
    bindings['ipSets']['piiLanguage'] = bindings['ipSets']['foundry'].copy()
    if 'pii' in bindings['subnets']:
        bindings['ips']['pii'] = str(ip_network(bindings['subnets']['pii'])[4])
        bindings['ipSets']['piiCreative'] = fixture_foundry_ips(config, 'foundryCreative')
    bindings['ipSets']['piiReceipts'] = [str(ip_network(bindings['subnets']['pep'])[36])]
    for _, address in fixture_archive_ips(config):
        bindings['ipSets']['auditFoundryBlob'].append(address)
    for key in AI_ACCOUNT_SUFFIXES:
        if key != 'foundryLanguage':
            bindings['ipSets']['foundry'].extend(fixture_foundry_ips(config, key))
    bindings['ipSets']['foundry'].sort()
    if 'relay' in bindings['subnets']:
        bindings['ips']['relay'] = str(ip_network(bindings['subnets']['relay'])[4])
        bindings['ips']['index'] = str(ip_network(bindings['subnets']['index'])[4])
        bindings['ipSets']['auditEventHub'] = [str(ip_network(bindings['subnets']['pep'])[16])]
    sources = nsg._rdp_sources(config, bindings['subnets'])
    if sources:
        bindings['cidrs'] = {'rdpSources': sources}
        bindings['ipSets']['certificateBlob'] = [str(ip_network(bindings['subnets']['pep'])[24])]
    if 'inspection' in bindings['subnets']:
        pep = ip_network(bindings['subnets']['pep'])
        for key, offset in (('firewallRootVault', 22), ('firewallIntermediateVault', 23), ('certificateBlob', 24)):
            bindings['ipSets'][key] = [str(pep[offset])]
    return bindings


def fixture_archive_ips(config):
    subnet = ip_network(config['network']['subnetPrefixes']['pep'])
    return [(archive, str(subnet[40 + index])) for index, archive in enumerate(foundry_audit_collectors(config))]


def fixture_foundry_ips(config, key):
    offsets = {'foundryLanguage': (4, 5), 'foundryAudio': (26, 27), 'foundryCreative': (28, 29),
               'foundryWorkflow': (30, 31), DOCUMENT_ACCOUNT_KEY: (32,)}
    subnet = ip_network(config['network']['subnetPrefixes']['pep'])
    return [str(subnet[offset]) for offset in offsets[key]]


def writable(canonical):
    result = {k: canonical[k] for k in ('priority', 'direction', 'access', 'protocol')}
    for one, many in nsg._PAIRS:
        values = canonical[one]
        result[one if len(values) == 1 else many] = values[0] if len(values) == 1 else list(values)
    result['provisioningState'] = 'Succeeded'
    return result


class MemoryTransport:
    """Store synthetic resources and implement conditional child-only mutations."""
    def __init__(self, config, *, empty=False):
        self.config = config; self.bindings = fixture_bindings(config); self.resources = {}; self.calls = []
        self.role_assignment_collections = {}
        self.serial = 1; self.get_hook = None; self.fail_after_put = False; self.hold_pending = False
        self.config = copy.deepcopy(config)
        self.groups, self.stem, self.prefixes = nsg._scope(config)
        self.tags = {'azd-product': config['productName'], 'azd-env-name': config['environmentName']}
        self.nw = self.groups['nw']+'/providers/Microsoft.Network/'
        self.vnet_id = self.nw+'virtualNetworks/vnet-'+self.stem
        self.portal_route_table_id = self.nw + 'routeTables/rt-' + self.stem + '-portal'
        self.firewall_id = self.nw + 'azureFirewalls/afw-' + self.stem
        self.firewall_ip = str(ipaddress.ip_network(self.prefixes['firewall'])[4])
        subnet_names = {
            'agw': 'AppGatewaySubnet', 'apim': 'ApiManagementSubnet', 'pep': 'PrivateEndpointSubnet',
            'management': 'ManagementSubnet', 'portal': 'PortalSubnet', 'broker': 'CredentialBrokerSubnet',
            'firewall': 'AzureFirewallSubnet',
        }
        has_audit = 'relay' in self.prefixes
        has_ca = 'inspection' in self.prefixes
        has_build = 'build' in self.prefixes
        has_pii = 'pii' in self.prefixes
        if has_pii:
            subnet_names['pii'] = 'PiiMaskingSubnet'
        if has_audit:
            subnet_names['relay'] = 'AuditRelaySubnet'
            subnet_names['index'] = 'AuditIndexSubnet'
        if has_ca:
            subnet_names['inspection'] = 'FirewallCaJobSubnet'
        if has_build:
            subnet_names['build'] = 'BuildWorkerSubnet'
        self.subnets = {key: self.vnet_id + '/subnets/' + name for key, name in subnet_names.items()}
        for module, identity in self.groups.items():
            self.resources[identity] = {'id': identity, 'name': identity.rsplit('/', 1)[-1],
                                        'tags': {**self.tags, 'module': module}}
        subnet_properties = []
        for key, identity in self.subnets.items():
            properties = {'addressPrefix': self.prefixes[key]}
            if key == 'pep':
                properties['privateEndpointNetworkPolicies'] = 'NetworkSecurityGroupEnabled'
            if key == 'pii':
                properties['defaultOutboundAccess'] = False
                properties['delegations'] = [{'properties': {'serviceName': 'Microsoft.App/environments'}}]
            if key in ('portal', 'broker', 'relay', 'index', 'pii', 'build'):
                route_table = self.nw + 'routeTables/rt-' + self.stem + '-' + nsg.SUFFIXES[key]
                properties.update(routeTable={'id': route_table}, defaultOutboundAccess=False)
            if key == 'inspection':
                properties.update(defaultOutboundAccess=False,
                    networkSecurityGroup={'id': self.nw + 'networkSecurityGroups/nsg-' + self.stem + '-inspection'},
                    routeTable={'id': self.nw + 'routeTables/rt-' + self.stem + '-inspection'},
                    natGateway={'id': self.nw + 'natGateways/ng-' + self.stem + '-firewall-ca'})
            elif key != 'firewall':
                properties['networkSecurityGroup'] = {'id': self.nsg_id(key)}
            subnet_properties.append({'id': identity, 'name': identity.rsplit('/', 1)[-1], 'properties': properties})
        self.add(self.vnet_id, 'Microsoft.Network/virtualNetworks', {'subnets': subnet_properties})
        firewall_policy_id = self.nw + 'firewallPolicies/afwp-' + self.stem
        self.add(firewall_policy_id, 'Microsoft.Network/firewallPolicies',
                 {'dnsSettings': {'enableProxy': True, 'servers': []}})
        self.add(self.firewall_id, 'Microsoft.Network/azureFirewalls', {
            'firewallPolicy': {'id': firewall_policy_id},
            'ipConfigurations': [{'properties': {
                'privateIPAddress': self.firewall_ip, 'subnet': {'id': self.subnets['firewall']}}}],
        })
        self.add(self.portal_route_table_id, 'Microsoft.Network/routeTables', {
            'disableBgpRoutePropagation': True,
            'routes': [{'name': name, 'properties': {'addressPrefix': destination,
                        'nextHopType': 'VirtualAppliance', 'nextHopIpAddress': self.firewall_ip}}
                       for name, destination in (('default-egress', '0.0.0.0/0'),
                                                 ('agw-return', self.prefixes['agw']))],
        })
        for role in ('relay', 'index', 'pii', 'build'):
            if role in self.prefixes:
                suffix = nsg.SUFFIXES[role]
                self.add(self.nw + 'routeTables/rt-' + self.stem + '-' + suffix, 'Microsoft.Network/routeTables', {
                    'disableBgpRoutePropagation': True, 'routes': [{'name': 'default-egress', 'properties': {
                        'addressPrefix': '0.0.0.0/0', 'nextHopType': 'VirtualAppliance', 'nextHopIpAddress': self.firewall_ip}}],
                })
        rdp = config.get('management', {}).get('accessMode') == 'private' and 'cidrs' in self.bindings
        manifest = nsg._fixed_catalog(audit=has_audit, firewall_ca=has_ca, build=has_build, rdp=rdp, pii=has_pii)
        for key in nsg._active_groups(config):
            rules = [] if empty else [self.child(self.nsg_id(key), name, nsg._definition(rule, self.bindings))
                    for name, rule in manifest[key]['rules'].items()]
            self.add(self.nsg_id(key), nsg.NSG_TYPE, {'securityRules': rules, 'defaultSecurityRules': self.defaults(key),
                     'subnets': [{'id': self.subnets[key]}], 'networkInterfaces': []})
        for key, suffix in (('firewallPublic', 'pip-afw-'), ('appGatewayPublic', 'pip-agw-')):
            self.add(self.nw+'publicIPAddresses/'+suffix+self.stem, 'Microsoft.Network/publicIPAddresses',
                     {'ipAddress': self.bindings['ips'][key], 'publicIPAllocationMethod': 'Static'})
        svc = self.groups['svc']+'/providers/'
        self.add(svc+'Microsoft.ApiManagement/service/apim-'+self.stem+'-abc123', 'Microsoft.ApiManagement/service',
                 {'privateIPAddresses': [self.bindings['ips']['apim']], 'virtualNetworkType': 'Internal',
                  'virtualNetworkConfiguration': {'subnetResourceId': self.subnets['apim']}})
        environments = [('portal', ''), ('broker', '-broker')]
        if has_pii:
            environments.append(('pii', '-pii'))
        if has_audit:
            environments.extend([('relay', '-audit'), ('index', '-audit-index')])
        for key, suffix in environments:
            group = self.groups['monitor' if key == 'index' else 'svc']
            self.add(group+'/providers/Microsoft.App/managedEnvironments/cae-'+self.stem+suffix, 'Microsoft.App/managedEnvironments',
                     {'staticIp': self.bindings['ips'][key], 'publicNetworkAccess': 'Disabled', 'vnetConfiguration': {
                         'internal': True, 'infrastructureSubnetId': self.subnets[key]}})
        self.vm_id = self.groups['maint']+'/providers/Microsoft.Compute/virtualMachines/vm-'+self.stem+'-management'
        self.nic_id = self.groups['maint']+'/providers/Microsoft.Network/networkInterfaces/nic-'+self.stem+'-management'
        self.add(self.vm_id, 'Microsoft.Compute/virtualMachines', {
            'networkProfile': {'networkInterfaces': [{'id': self.nic_id}]}})
        self.add(self.nic_id, 'Microsoft.Network/networkInterfaces', {'virtualMachine': {'id': self.vm_id},
                 'ipConfigurations': [{'properties': {'subnet': {'id': self.subnets['management']}, 'privateIPAddress': self.bindings['ips']['management']}}]})
        mon = self.groups['monitor'] + '/providers/Microsoft.Storage/storageAccounts/'
        self.maintenance = self.groups['maint'] + '/providers/Microsoft.Storage/storageAccounts/st' + self.stem.replace('-', '') + 'ops'
        foundry_type = 'Microsoft.CognitiveServices/accounts'
        foundry_targets = tuple((key, 'foundry' + suffix, svc + foundry_type + '/' + ai_account_name(self.stem, key),
                                 foundry_type, ['account']) for key, suffix in AI_ACCOUNT_SUFFIXES.items())
        targets = (*foundry_targets,
                   ('piiReceipts', 'pii-receipts', svc+'Microsoft.DocumentDB/databaseAccounts/cosno-'+self.stem+'-pii',
                    'Microsoft.DocumentDB/databaseAccounts', ['Sql']),
                   ('keyVault', 'kv', svc + f'Microsoft.KeyVault/vaults/kv-{self.stem}-app', 'Microsoft.KeyVault/vaults', ['vault']),
                   ('apimKeyVault', 'kv-api', svc+'Microsoft.KeyVault/vaults/kv-'+self.stem+'-api', 'Microsoft.KeyVault/vaults', ['vault']),
                   ('registry', 'acr', svc+'Microsoft.ContainerRegistry/registries/cr'+self.stem.replace('-', '')+'app', 'Microsoft.ContainerRegistry/registries', ['registry']),
                   ('sql', 'sql', svc+'Microsoft.Sql/servers/sql-'+self.stem, 'Microsoft.Sql/servers', ['sqlServer']),
                   ('maintenanceBlob', 'ops', self.maintenance, 'Microsoft.Storage/storageAccounts', ['blob']),
                   ('auditPlatformBlob', 'audit-platform-blob', mon+'st'+self.stem.replace('-', '')+'plat', 'Microsoft.Storage/storageAccounts', ['blob']),
                   ('auditFoundryBlob', 'audit-document-intelligence-blob', mon + audit_storage_account_name(
                       self.stem, 'collectDocumentIntelligence', document_region=config['documentIntelligenceLocation']),
                    'Microsoft.Storage/storageAccounts', ['blob']))
        archives = {archive['key']: archive for archive in foundry_audit_collectors(config)}
        archive_ips = {archive['key']: address for archive, address in fixture_archive_ips(config)}
        targets += tuple((key, archive['endpointSuffix'], mon + archive['name'], 'Microsoft.Storage/storageAccounts', ['blob'])
                         for key, archive in archives.items())
        if has_audit:
            namespace = self.groups['monitor'] + '/providers/Microsoft.EventHub/namespaces/evhns-' + self.stem + '-audit'
            targets += (('auditEventHub', 'audit-event-hub', namespace, 'Microsoft.EventHub/namespaces', ['namespace']),)
        if has_ca:
            vault_prefix = svc + 'Microsoft.KeyVault/vaults/kv-' + self.stem
            cert_storage = svc + 'Microsoft.Storage/storageAccounts/st' + self.stem.replace('-', '') + 'cert'
            targets += (('firewallRootVault', 'kv-rca', vault_prefix + '-rca', 'Microsoft.KeyVault/vaults', ['vault']),
                        ('firewallIntermediateVault', 'kv-ica', vault_prefix + '-ica', 'Microsoft.KeyVault/vaults', ['vault']),
                        ('certificateBlob', 'certificate-blob', cert_storage, 'Microsoft.Storage/storageAccounts', ['blob']))
        for key, suffix, target_id, kind, group_ids in targets:
            security = {'publicNetworkAccess': 'Disabled', 'disableLocalAuth': True} if key in ('auditEventHub', DOCUMENT_ACCOUNT_KEY, 'piiReceipts') else {}
            region = (archives[key]['location'] if key in archives else
                      config['documentIntelligenceLocation'] if key in (DOCUMENT_ACCOUNT_KEY, 'auditFoundryBlob') else
                      config['foundryLocations'].get(key, config['location']))
            self.add(target_id, kind, security, location=region)
            if key == DOCUMENT_ACCOUNT_KEY:
                self.resources[target_id]['kind'] = 'FormRecognizer'
            if key == 'maintenanceBlob':
                self.resources[target_id]['kind'] = 'StorageV2'
                self.resources[target_id]['tags']['module'] = 'maint'
                self.resources[target_id]['properties'].update(
                    publicNetworkAccess='Disabled', allowSharedKeyAccess=False, allowBlobPublicAccess=False,
                    supportsHttpsTrafficOnly=True, minimumTlsVersion='TLS1_2',
                    networkAcls={'defaultAction': 'Deny', 'bypass': 'None', 'ipRules': [], 'virtualNetworkRules': []})
            pe_id = self.nw+'privateEndpoints/pep-'+self.stem+'-'+suffix
            nic_id = self.nw+'networkInterfaces/nic-'+suffix+'-synthetic'
            self.add(pe_id, 'Microsoft.Network/privateEndpoints', {'subnet': {'id': self.subnets['pep']},
                     'privateLinkServiceConnections': [{'properties': {'privateLinkServiceId': target_id, 'groupIds': group_ids,
                         'privateLinkServiceConnectionState': {'status': 'Approved'}}}], 'networkInterfaces': [{'id': nic_id}]})
            if key in AI_ACCOUNT_SUFFIXES:
                addresses = fixture_foundry_ips(config, key)
            elif key == 'auditFoundryBlob':
                addresses = self.bindings['ipSets'][key][:2]
            elif key in archive_ips:
                addresses = [archive_ips[key]]
            else:
                addresses = self.bindings['ipSets'][key]
            self.add(nic_id, 'Microsoft.Network/networkInterfaces', {'privateEndpoint': {'id': pe_id},
                     'ipConfigurations': [{'properties': {'subnet': {'id': self.subnets['pep']}, 'privateIPAddress': ip}}
                                           for ip in addresses]})

    def nsg_id(self, group): return self.nw+'networkSecurityGroups/nsg-'+self.stem+'-'+nsg.SUFFIXES[group]

    def add(self, identity, kind, properties, *, location='japaneast'):
        self.resources[identity] = {'id': identity, 'name': identity.rsplit('/', 1)[-1], 'type': kind,
            'location': location, 'tags': copy.deepcopy(self.tags), 'etag': '"parent-1"',
            'properties': {'provisioningState': 'Succeeded', **copy.deepcopy(properties)}}

    def child(self, parent_id, name, canonical):
        return {'id': parent_id+'/securityRules/'+name, 'name': name, 'type': nsg.NSG_TYPE+'/securityRules',
                'etag': '"child-1"', 'properties': writable(canonical)}

    def defaults(self, group):
        result = []
        for name, direction, priority, access, src, dst in (
            ('AllowVnetInBound', 'Inbound', 65000, 'Allow', 'VirtualNetwork', 'VirtualNetwork'),
            ('AllowAzureLoadBalancerInBound', 'Inbound', 65001, 'Allow', 'AzureLoadBalancer', '*'),
            ('DenyAllInBound', 'Inbound', 65500, 'Deny', '*', '*'),
            ('AllowVnetOutBound', 'Outbound', 65000, 'Allow', 'VirtualNetwork', 'VirtualNetwork'),
            ('AllowInternetOutBound', 'Outbound', 65001, 'Allow', '*', 'Internet'),
            ('DenyAllOutBound', 'Outbound', 65500, 'Deny', '*', '*')):
            result.append({'id': self.nsg_id(group)+'/defaultSecurityRules/'+name, 'name': name,
                'properties': {'direction': direction, 'priority': priority, 'access': access, 'protocol': '*',
                    'sourcePortRange': '*', 'destinationPortRange': '*', 'sourceAddressPrefix': src, 'destinationAddressPrefix': dst}})
        return result

    def mutations(self): return [c for c in self.calls if c['method'] != 'GET']

    def request(self, method, path, body=None, headers=None):
        identity = path.split('?', 1)[0]
        self.calls.append({'method': method, 'path': path, 'body': copy.deepcopy(body), 'headers': copy.deepcopy(headers)})
        if method=='GET' and self.get_hook: self.get_hook(self, identity)
        if method == 'GET' and identity.endswith('/providers/Microsoft.Authorization/roleAssignments'):
            return {'statusCode': 200, 'body': copy.deepcopy(
                self.role_assignment_collections.get(identity, {'value': []}))}
        if '/securityRules/' in identity:
            parent_id, name = identity.split('/securityRules/', 1); parent = self.resources.get(parent_id)
            child = next((r for r in parent['properties']['securityRules'] if r['name']==name), None) if parent else None
            if method=='GET': return {'statusCode': 200 if child else 404, 'body': copy.deepcopy(child)}
            if not child: return {'statusCode': 404, 'body': None}
            if headers != {'If-Match': child['etag']}: return {'statusCode': 412, 'body': None}
            self.serial += 1
            if method=='PUT':
                child['properties'] = {**copy.deepcopy(body['properties']), 'provisioningState': 'Updating' if self.hold_pending else 'Succeeded'}
                child['etag'] = '"child-'+str(self.serial)+'"'
            elif method=='DELETE': parent['properties']['securityRules'].remove(child)
            else: raise AssertionError('Only child PUT/DELETE is permitted')
            parent['etag'] = '"parent-'+str(self.serial)+'"'
            parent['properties']['provisioningState'] = 'Updating' if self.hold_pending else 'Succeeded'
            if self.fail_after_put and method=='PUT': self.fail_after_put=False; raise OSError('Synthetic dropped response')
            return {'statusCode': 200 if method=='PUT' else 204, 'body': copy.deepcopy(child)}
        if method != 'GET': raise AssertionError('No parent or topology mutation is permitted')
        value = copy.deepcopy(self.resources.get(identity))
        if value and value.get('type') == 'Microsoft.App/managedEnvironments' and path.endswith('?api-version=2025-01-01'):
            value['properties'].pop('publicNetworkAccess', None)
        return {'statusCode': 200 if value else 404, 'body': value}

    def deploy_fixed(self):
        manifest = {'groups': nsg._fixed_catalog(firewall_ca='inspection' in self.prefixes)}
        for group in nsg.GROUPS:
            identity = self.nsg_id(group)
            if identity not in self.resources:
                self.add(identity, nsg.NSG_TYPE, {'securityRules': [], 'defaultSecurityRules': self.defaults(group),
                         'subnets': [{'id': self.subnets[group]}], 'networkInterfaces': []})
                subnet = next(s for s in self.resources[self.vnet_id]['properties']['subnets'] if s['id']==self.subnets[group])
                subnet['properties']['networkSecurityGroup'] = {'id': identity}
            parent = self.resources[identity]
            for name, rule in manifest['groups'][group]['rules'].items():
                parent['properties']['securityRules'] = [r for r in parent['properties']['securityRules'] if r['name']!=name]
                parent['properties']['securityRules'].append(self.child(identity, name, nsg._definition(rule, self.bindings)))


class FixedNsgValidationTests(unittest.TestCase):
    def test_active_nsg_catalogs_assign_unique_priorities_per_direction(self):
        for audit in (False, True):
            for certificate in (False, True):
                catalog = nsg._fixed_catalog(certificate=certificate, audit=audit)
                for group, definition in catalog.items():
                    with self.subTest(group=group, certificate=certificate, audit=audit):
                        rules = definition['rules']
                        priorities = {(rule['direction'], rule['priority']) for rule in rules.values()}
                        self.assertEqual(len(priorities), len(rules))

    def test_all_profiles_accept_the_same_application_gateway_listener_sources(self):
        for profile in ('dev', 'stg', 'prod'):
            with self.subTest(profile=profile):
                config = {**fixture_config(), 'capacityProfile': profile}
                transport = MemoryTransport(config)
                nsg.verify_fixed_nsg_before_deployment(config, transport)
                nsg.verify_fixed_nsg_after_deployment(config, transport)

    def test_narrowed_application_gateway_listener_stops_redeployment_before_writes(self):
        for suffix in ('http', 'https'):
            with self.subTest(listener=suffix):
                transport = MemoryTransport(self.config)
                rules = transport.resources[transport.nsg_id('agw')]['properties']['securityRules']
                listener = next(rule for rule in rules if rule['name'] == f'allow-client-{suffix}-ingress')
                listener['properties']['sourceAddressPrefix'] = '203.0.113.128/26'

                with self.assertRaisesRegex(nsg.FixedNsgError, 'manually modified'):
                    nsg.verify_fixed_nsg_before_deployment(self.config, transport)
                self.assertFalse(transport.mutations())

    def setUp(self):
        self.config = fixture_config()

    def test_read_only_discovery_checks_all_pe_ips_and_does_not_write(self):
        transport = MemoryTransport(self.config)
        self.assertEqual(nsg.read_fixed_nsg_bindings(self.config, transport), transport.bindings)
        self.assertFalse(transport.mutations())


    def test_firewall_ca_prelude_verifies_the_fixed_rule_without_a_firewall(self):
        config = fixture_config()
        config['network']['subnetPrefixes']['inspection'] = '198.51.100.128/27'
        transport = MemoryTransport(config, empty=True)
        transport.resources[transport.vnet_id]['properties']['subnets'] = [
            subnet for subnet in transport.resources[transport.vnet_id]['properties']['subnets']
            if subnet['id'] in (transport.subnets['pep'], transport.subnets['inspection'])
        ]
        for key in ('agw', 'apim', 'management', 'portal', 'broker'):
            del transport.resources[transport.nsg_id(key)]
        policy = transport.nw + 'firewallPolicies/afwp-' + transport.stem
        del transport.resources[policy]
        pep = transport.nsg_id('pep')
        expected = nsg._fixed_catalog(firewall_ca=True)['pep']['rules']
        transport.resources[pep]['properties']['securityRules'] = [
            transport.child(pep, name, nsg._definition(expected[name], transport.bindings))
            for name in ('deny-any-ingress', 'allow-inspection-https-ingress')
        ]
        nsg.verify_fixed_nsg_before_deployment(config, transport)
        self.assertFalse(any(call['path'].startswith(policy) for call in transport.calls))
        self.assertFalse(transport.mutations())

        transport.resources[pep]['properties']['securityRules'][1]['properties']['destinationAddressPrefixes'].append('10.70.1.4/32')
        with self.assertRaisesRegex(nsg.FixedNsgError, 'unknown, manually modified or conflicting child rule'):
            nsg.verify_fixed_nsg_before_deployment(config, transport)
        self.assertFalse(transport.mutations())

    def test_complete_network_verifies_the_ca_subnet_and_both_vault_endpoints(self):
        config = fixture_config()
        config['network']['subnetPrefixes']['inspection'] = '198.51.100.128/27'
        transport = MemoryTransport(config)
        nsg.verify_fixed_nsg_after_deployment(config, transport)

        endpoint_id = transport.nw + 'privateEndpoints/pep-' + transport.stem + '-kv-ica'
        connection = transport.resources[endpoint_id]['properties']['privateLinkServiceConnections'][0]['properties']
        connection['privateLinkServiceId'] = connection['privateLinkServiceId'].removesuffix('-ica') + '-tls'
        with self.assertRaisesRegex(nsg.FixedNsgError, 'service connection is unverified'):
            nsg.verify_fixed_nsg_after_deployment(config, transport)
        self.assertFalse(transport.mutations())

    def test_broker_bindings_reject_shared_route_table_or_public_access(self):
        for issue in ('route-table', 'public-access', 'public-access-unknown'):
            transport = MemoryTransport(self.config)
            if issue == 'route-table':
                subnet = next(item for item in transport.resources[transport.vnet_id]['properties']['subnets']
                              if item['id'] == transport.subnets['broker'])
                subnet['properties']['routeTable']['id'] = transport.nw + 'routeTables/rt-' + transport.stem + '-portal'
                expected = 'Broker subnet route table'
            else:
                environment = transport.groups['svc'] + '/providers/Microsoft.App/managedEnvironments/cae-' + transport.stem + '-broker'
                properties = transport.resources[environment]['properties']
                if issue == 'public-access':
                    properties['publicNetworkAccess'] = 'Enabled'
                else:
                    properties.pop('publicNetworkAccess')
                expected = 'Broker ACA environment'
            with self.subTest(issue=issue), self.assertRaisesRegex(nsg.FixedNsgError, expected):
                nsg.read_fixed_nsg_bindings(self.config, transport)
            self.assertFalse(transport.mutations())


    def test_audit_network_completion_verifies_firewall_and_event_hubs_private_access(self):
        config = fixture_config()
        config['network']['subnetPrefixes']['relay'] = '203.0.113.192/26'
        config['network']['subnetPrefixes']['index'] = '203.0.113.32/27'
        transport = MemoryTransport(config)
        nsg.verify_fixed_nsg_after_deployment(config, transport)
        self.assertFalse(transport.mutations())
        index = (transport.groups['monitor'] + '/providers/Microsoft.App/managedEnvironments/cae-'
                 + transport.stem + '-audit-index')
        index_network = transport.resources[index]['properties']['vnetConfiguration']
        index_network['infrastructureSubnetId'] = transport.subnets['relay']
        with self.assertRaisesRegex(nsg.FixedNsgError, 'ACA environment subnet differs'):
            nsg.verify_fixed_nsg_after_deployment(config, transport)
        index_network['infrastructureSubnetId'] = transport.subnets['index']
        namespace = transport.groups['monitor'] + '/providers/Microsoft.EventHub/namespaces/evhns-' + transport.stem + '-audit'
        transport.resources[namespace]['properties']['disableLocalAuth'] = False
        with self.assertRaisesRegex(nsg.FixedNsgError, 'Private Link and Entra authentication'):
            nsg.verify_fixed_nsg_after_deployment(config, transport)
        transport.resources[namespace]['properties']['disableLocalAuth'] = True
        for suffix in ('-relay', '-index'):
            route = transport.nw + 'routeTables/rt-' + transport.stem + suffix
            properties = transport.resources[route]['properties']['routes'][0]['properties']
            properties['nextHopType'] = 'Internet'
            with self.assertRaisesRegex(nsg.FixedNsgError, 'public traffic uses the owned Firewall'):
                nsg.verify_fixed_nsg_after_deployment(config, transport)
            properties['nextHopType'] = 'VirtualAppliance'
        self.assertFalse(transport.mutations())

    def test_pii_subnet_addition_resumes_with_only_unattached_static_rules(self):
        config = fixture_config()
        config['network']['subnetPrefixes'].update(relay='203.0.113.128/26', index='203.0.113.192/27')
        old = MemoryTransport(config)
        config['network']['subnetPrefixes']['pii'] = '203.0.113.64/26'
        built = MemoryTransport(config)
        identifier = built.nsg_id('pii')
        old.resources[identifier] = copy.deepcopy(built.resources[identifier])
        props = old.resources[identifier]['properties']
        props['subnets'] = []
        rules = {rule['name']: rule for rule in props['securityRules']}
        props['securityRules'] = [rules['allow-apim-https-ingress'], rules['allow-monitor-egress']]
        nsg.verify_fixed_nsg_before_deployment(config, old)
        with self.assertRaises(nsg.FixedNsgError):
            nsg.verify_fixed_nsg_after_deployment(config, old)
        for key in ('networkInterfaces', 'subnets'):
            props[key] = [{'id': old.subnets['broker']}]
            with self.subTest(association=key), self.assertRaises(nsg.FixedNsgError):
                nsg.verify_fixed_nsg_before_deployment(config, old)
            props[key] = []
        for name in ('allow-receipts-https-egress', 'deny-any-ingress'):
            props['securityRules'].append(rules[name])
            with self.subTest(rule=name), self.assertRaises(nsg.FixedNsgError):
                nsg.verify_fixed_nsg_before_deployment(config, old)
            props['securityRules'].pop()
        for group in ('apim', 'pep'):
            target = old.resources[old.nsg_id(group)]['properties']['securityRules']
            target.append(next(rule for rule in built.resources[built.nsg_id(group)]['properties']['securityRules']
                               if rule['name'].startswith('allow-pii-')))
            with self.subTest(peer=group), self.assertRaises(nsg.FixedNsgError):
                nsg.verify_fixed_nsg_before_deployment(config, old)
            target.pop()
        props['securityRules'][0]['properties']['sourceAddressPrefix'] = old.prefixes['broker']
        with self.assertRaisesRegex(nsg.FixedNsgError, 'manually modified'):
            nsg.verify_fixed_nsg_before_deployment(config, old)
        self.assertFalse(old.mutations())

    def test_pii_platform_uses_its_dedicated_subnet_and_only_the_inference_endpoint_sets(self):
        config = fixture_config()
        config['network']['subnetPrefixes'].update(relay='203.0.113.128/26', index='203.0.113.192/27')
        existing = MemoryTransport(config)
        config['network']['subnetPrefixes']['pii'] = '203.0.113.64/26'
        nsg.verify_fixed_nsg_before_deployment(config, existing)
        with self.assertRaisesRegex(nsg.FixedNsgError, 'subnet inventory'):
            nsg.verify_fixed_nsg_after_deployment(config, existing)
        transport = MemoryTransport(config)
        nsg.verify_fixed_nsg_before_deployment(config, transport)
        nsg.verify_fixed_nsg_after_deployment(config, transport)
        routes = transport.resources[transport.nw + 'routeTables/rt-' + transport.stem + '-pii']['properties']['routes']
        routes[0]['properties']['nextHopType'] = 'Internet'
        with self.assertRaisesRegex(nsg.FixedNsgError, 'public traffic uses the owned Firewall'):
            nsg.verify_fixed_nsg_after_deployment(config, transport)
        routes[0]['properties']['nextHopType'] = 'VirtualAppliance'
        subnet = next(v for v in transport.resources[transport.vnet_id]['properties']['subnets']
                      if v['name'] == 'PiiMaskingSubnet')
        subnet['properties']['defaultOutboundAccess'] = True
        with self.assertRaisesRegex(nsg.FixedNsgError, 'disable default outbound'):
            nsg.verify_fixed_nsg_before_deployment(config, transport)
        subnet['properties']['defaultOutboundAccess'] = False
        subnet['properties']['delegations'] = []
        with self.assertRaisesRegex(nsg.FixedNsgError, 'delegated exclusively'):
            nsg.verify_fixed_nsg_before_deployment(config, transport)
        subnet['properties']['delegations'] = [{'properties': {'serviceName': 'Microsoft.App/environments'}}]
        rules = transport.resources[transport.nsg_id('pii')]['properties']['securityRules']
        destinations = next(v['properties']['destinationAddressPrefixes'] for v in rules
                            if v['name'] == 'allow-foundry-https-egress')
        expected = [ip + '/32' for key in ('foundryLanguage', 'foundryCreative')
                    for ip in fixture_foundry_ips(config, key)]
        self.assertCountEqual(destinations, expected)
        destinations.append(fixture_foundry_ips(config, 'foundryAudio')[0] + '/32')
        with self.assertRaisesRegex(nsg.FixedNsgError, 'manually modified'):
            nsg.verify_fixed_nsg_after_deployment(config, transport)
        self.assertFalse(transport.mutations())

    def test_audit_blob_discovery_keeps_every_ip_across_every_endpoint_nic(self):
        transport = MemoryTransport(self.config)
        for key, suffix, address in (('auditPlatformBlob', 'audit-platform-blob', '10.70.1.16'),
                                     ('auditFoundryBlob', 'audit-document-intelligence-blob', '10.70.1.17')):
            pe_id = transport.nw + 'privateEndpoints/pep-' + transport.stem + '-' + suffix
            nic_id = transport.nw + 'networkInterfaces/nic-' + suffix + '-additional'
            transport.resources[pe_id]['properties']['networkInterfaces'].append({'id': nic_id})
            transport.add(nic_id, 'Microsoft.Network/networkInterfaces', {
                'privateEndpoint': {'id': pe_id}, 'ipConfigurations': [{'properties': {
                    'subnet': {'id': transport.subnets['pep']}, 'privateIPAddress': address}}]})
            transport.bindings['ipSets'][key].append(address)
            transport.bindings['ipSets'][key].sort()
        discovered = nsg.read_fixed_nsg_bindings(self.config, transport)
        self.assertEqual(discovered, transport.bindings)
        manifest = nsg._catalog('core-rules.json')
        for key, suffix in (('auditPlatformBlob', 'platform'), ('auditFoundryBlob', 'foundry')):
            allowed = [ip + '/32' for ip in discovered['ipSets'][key]]
            for group, name in (('management', f'allow-audit-{suffix}-blob-https-egress'),
                                ('pep', f'allow-management-audit-{suffix}-blob-https-ingress')):
                with self.subTest(group=group, storage=key):
                    rule = nsg._definition(manifest['groups'][group]['rules'][name], discovered)
                    self.assertEqual(rule['sourceAddressPrefix'], [discovered['ips']['management'] + '/32'])
                    self.assertEqual(rule['destinationAddressPrefix'], allowed)
                    self.assertEqual(rule['destinationPortRange'], ['443'])
        self.assertFalse(transport.mutations())

    def test_regional_archive_requires_verified_endpoint_for_the_combined_binding(self):
        transport = MemoryTransport(self.config)
        _, old_ip = next((archive, address) for archive, address in fixture_archive_ips(self.config) if archive['role'] == 'audio')
        self.config['foundryLocations']['foundryAudio'] = 'westus3'
        target = (transport.groups['svc'] + '/providers/Microsoft.CognitiveServices/accounts/'
                  + ai_account_name(transport.stem, 'foundryAudio'))
        transport.resources[target]['location'] = 'westus3'
        bindings = nsg.read_fixed_nsg_bindings(self.config, transport, permit_pending_bindings=True)
        self.assertNotIn('auditFoundryBlob', bindings['ipSets'])

        archive = next(item for item in foundry_audit_collectors(self.config) if item['role'] == 'audio')
        account = transport.groups['monitor'] + '/providers/Microsoft.Storage/storageAccounts/' + archive['name']
        endpoint = transport.nw + 'privateEndpoints/pep-' + transport.stem + '-' + archive['endpointSuffix']
        nic = transport.nw + 'networkInterfaces/nic-regional-audit-synthetic'
        subnet = transport.subnets['pep']
        address = str(ip_network(self.config['network']['subnetPrefixes']['pep'])[63])
        transport.add(account, 'Microsoft.Storage/storageAccounts', {}, location='westus3')
        transport.add(endpoint, 'Microsoft.Network/privateEndpoints', {
            'subnet': {'id': subnet}, 'networkInterfaces': [{'id': nic}], 'privateLinkServiceConnections': [
                {'properties': {'privateLinkServiceId': account, 'groupIds': ['blob'],
                                'privateLinkServiceConnectionState': {'status': 'Approved'}}}],
        })
        transport.add(nic, 'Microsoft.Network/networkInterfaces', {
            'privateEndpoint': {'id': endpoint}, 'ipConfigurations': [
                {'properties': {'subnet': {'id': subnet}, 'privateIPAddress': address}}],
        })
        bindings = nsg.read_fixed_nsg_bindings(self.config, transport)
        self.assertEqual(bindings['ipSets']['auditFoundryBlob'],
                         sorted((set(transport.bindings['ipSets']['auditFoundryBlob']) - {old_ip}) | {address}))
        transport.resources[account]['location'] = self.config['documentIntelligenceLocation']
        with self.assertRaisesRegex(nsg.FixedNsgError, 'ownership, identity or location'):
            nsg.read_fixed_nsg_bindings(self.config, transport)
        self.assertFalse(transport.mutations())


    def test_audit_blob_foreign_or_incomplete_endpoint_stops_before_mutation(self):
        for change in ('target', 'group', 'approval', 'subnet', 'backlink', 'duplicate-ip', 'foreign-rg', 'missing-pe'):
            transport = MemoryTransport(self.config)
            pe_id = transport.nw + 'privateEndpoints/pep-' + transport.stem + '-audit-document-intelligence-blob'
            nic_id = transport.nw + 'networkInterfaces/nic-audit-document-intelligence-blob-synthetic'
            endpoint = transport.resources[pe_id]['properties']
            connection = endpoint['privateLinkServiceConnections'][0]['properties']
            if change == 'target': connection['privateLinkServiceId'] = '/synthetic/foreign-storage'
            elif change == 'group': connection['groupIds'] = ['file']
            elif change == 'approval': connection['privateLinkServiceConnectionState']['status'] = 'Pending'
            elif change == 'subnet': endpoint['subnet']['id'] = transport.subnets['management']
            elif change == 'backlink': transport.resources[nic_id]['properties']['privateEndpoint']['id'] = '/synthetic/foreign-pe'
            elif change == 'duplicate-ip':
                transport.resources[nic_id]['properties']['ipConfigurations'][0]['properties']['privateIPAddress'] = transport.bindings['ipSets']['auditPlatformBlob'][0]
            elif change == 'foreign-rg': transport.resources[transport.groups['monitor']]['tags'] = {'product': 'foreign'}
            else: transport.resources.pop(pe_id)
            with self.subTest(change=change), self.assertRaises(nsg.FixedNsgError):
                nsg.read_fixed_nsg_bindings(self.config, transport)
            self.assertFalse(transport.mutations())

    def test_long_azure_generated_nic_name_must_match_the_owning_endpoint(self):
        transport = MemoryTransport(self.config)
        endpoint_name = f'pep-{transport.stem}-audit-document-intelligence-blob'
        endpoint_id = transport.nw + 'privateEndpoints/' + endpoint_name
        interfaces = transport.resources[endpoint_id]['properties']['networkInterfaces']
        original_nic = transport.resources.pop(interfaces[0]['id'])
        uuid = str(UUID(int=42, version=4))
        for prefix, suffix, valid in ((endpoint_name.upper(), uuid, True),
                                      (endpoint_name[:43].upper(), uuid, True),
                                      ('x' + endpoint_name[1:43], uuid, False),
                                      (endpoint_name[:42], uuid, False),
                                      (endpoint_name + '-other', uuid, False),
                                      (endpoint_name[:43], uuid[:-1] + 'g', False)):
            with self.subTest(prefix=prefix, valid=valid):
                name = f'{prefix}.nic.{suffix}'
                self.assertGreater(len(name), 80)
                nic_id = transport.nw + 'networkInterfaces/' + name
                transport.resources[nic_id] = {**original_nic, 'id': nic_id, 'name': name}
                interfaces[0]['id'] = nic_id
                if valid:
                    nsg.verify_fixed_nsg_after_deployment(self.config, transport)
                else:
                    with self.assertRaisesRegex(nsg.FixedNsgError, 'owned endpoint NIC identity differs'):
                        nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        self.assertFalse(transport.mutations())


    def test_portal_terminal_rule_with_a_modified_tuple_stops_before_writes(self):
        transport = MemoryTransport(self.config)
        portal_nsg = transport.resources[transport.nsg_id('portal')]
        terminal = next(rule for rule in portal_nsg['properties']['securityRules'] if rule['name'] == 'deny-any-egress')
        terminal['properties']['priority'] = 4095
        with self.assertRaises(nsg.FixedNsgError):
            nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        self.assertEqual(transport.mutations(), [])

    def test_fixed_nsg_validation_rejects_direct_portal_access_from_management(self):
        for group, direction in (('portal', 'Inbound'), ('management', 'Outbound')):
            with self.subTest(group=group):
                transport = MemoryTransport(self.config)
                parent = transport.resources[transport.nsg_id(group)]
                ips = transport.bindings['ips']
                rule = {'priority': 777, 'direction': direction, 'access': 'Allow', 'protocol': 'Tcp',
                        'sourcePortRange': ['*'], 'destinationPortRange': ['443'],
                        'sourceAddressPrefix': [ips['management'] + '/32'],
                        'destinationAddressPrefix': [ips['portal'] + '/32']}
                parent['properties']['securityRules'].append(transport.child(parent['id'], 'manual-portal-access', rule))
                with self.assertRaises(nsg.FixedNsgError):
                    nsg.verify_fixed_nsg_before_deployment(self.config, transport)
                self.assertFalse(transport.mutations())


    def test_pending_audit_phase_cannot_ignore_a_rule_whose_binding_is_missing(self):
        transport = MemoryTransport(self.config)
        transport.resources.pop(transport.nw + 'privateEndpoints/pep-' + transport.stem + '-audit-platform-blob')
        with self.assertRaises(nsg.FixedNsgError):
            nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        self.assertFalse(transport.mutations())


    def test_unknown_manual_or_conflicting_rules_stop_before_any_mutation(self):
        for change in ('unknown', 'condition', 'operator', 'extra-property', 'priority'):
            transport = MemoryTransport(self.config)
            parent = transport.resources[transport.nsg_id('management')]
            if change in ('unknown', 'operator'):
                name = 'allow-operator-management' if change=='operator' else 'manual-enterprise-rule'
                properties = {'priority': 777, 'direction': 'Outbound', 'access': 'Allow', 'protocol': 'Tcp',
                              'sourcePortRange': ['*'], 'destinationPortRange': ['443'], 'sourceAddressPrefix': ['10.70.2.128/26'], 'destinationAddressPrefix': ['192.0.2.25/32']}
                parent['properties']['securityRules'].append(transport.child(parent['id'], name, properties))
            else:
                p = parent['properties']['securityRules'][0]['properties']
                if change=='condition': p['destinationAddressPrefix']='192.0.2.40/32'; p.pop('destinationAddressPrefixes', None)
                elif change=='extra-property': p['sourceApplicationSecurityGroups']=[{'id': '/synthetic/asg'}]
                elif change=='priority': p['priority']=230
            with self.subTest(change=change), self.assertRaises(nsg.FixedNsgError):
                nsg.verify_fixed_nsg_before_deployment(self.config, transport)
            self.assertFalse(transport.mutations())


    def test_wrong_pe_target_nic_backlink_subnet_or_group_ownership_stops_read_only(self):
        for change in ('target', 'backlink', 'subnet', 'ownership', 'firewall-nsg'):
            transport = MemoryTransport(self.config)
            if change=='target':
                pe = transport.resources[transport.nw+'privateEndpoints/pep-test-fixture-foundry-language']
                pe['properties']['privateLinkServiceConnections'][0]['properties']['privateLinkServiceId']='/synthetic/foreign-account'
            elif change=='backlink': transport.resources[transport.nw+'networkInterfaces/nic-foundry-language-synthetic']['properties']['privateEndpoint']['id']='/synthetic/foreign-pe'
            elif change=='subnet': transport.resources[transport.nic_id]['properties']['ipConfigurations'][0]['properties']['subnet']['id']=transport.subnets['apim']
            elif change=='ownership': transport.resources[transport.groups['svc']]['tags']={'product':'foreign'}
            else:
                subnet = next(s for s in transport.resources[transport.vnet_id]['properties']['subnets'] if s['name']=='AzureFirewallSubnet')
                subnet['properties']['networkSecurityGroup']={'id':transport.nsg_id('agw')}
            with self.subTest(change=change), self.assertRaises(nsg.FixedNsgError): nsg.read_fixed_nsg_bindings(self.config, transport)
            self.assertFalse(transport.mutations())


    def test_new_empty_and_static_only_builds_do_not_require_uncreated_ip_resources(self):
        transport = MemoryTransport(self.config, empty=True)
        for identity, value in list(transport.resources.items()):
            if value.get('type') and value['type'] not in (nsg.NSG_TYPE, 'Microsoft.Network/virtualNetworks'):
                transport.resources.pop(identity)
        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        manifest = nsg._catalog('core-rules.json')
        rule = manifest['groups']['agw']['rules']['allow-client-http-ingress']
        parent = transport.resources[transport.nsg_id('agw')]
        parent['properties']['securityRules'].append(transport.child(parent['id'], 'allow-client-http-ingress', nsg._definition(rule, transport.bindings)))
        transport.resources.pop(transport.groups['svc']+'/providers/Microsoft.ApiManagement/service/apim-test-fixture-abc123', None)
        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        self.assertFalse(transport.mutations())


    def partial_dynamic_build(self):
        transport = MemoryTransport(self.config)
        manifest = nsg._catalog('core-rules.json')
        for group in nsg.GROUPS:
            parent = transport.resources[transport.nsg_id(group)]
            parent['properties']['securityRules'] = [child for child in parent['properties']['securityRules']
                if not any(token.split(':', 1)[1] in ('portal', 'broker', 'registry', 'sql') and
                           token.split(':', 1)[0] in ('ip', 'address', 'ips', 'addresses')
                           for token in manifest['groups'][group]['rules'][child['name']]['source'] +
                                        manifest['groups'][group]['rules'][child['name']]['destination'])]
        unbuilt = {}
        for identity, value in list(transport.resources.items()):
            if (value.get('type') in ('Microsoft.App/managedEnvironments', 'Microsoft.Sql/servers',
                                      'Microsoft.ContainerRegistry/registries')
                    or identity.endswith(('-acr', '-sql', '/nic-acr-synthetic', '/nic-sql-synthetic'))):
                unbuilt[identity] = transport.resources.pop(identity)
        return transport, unbuilt


    def test_partial_dynamic_build_retries_without_reading_uncreated_later_stages(self):
        transport, unbuilt = self.partial_dynamic_build()
        for _ in range(2):
            nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        self.assertFalse(set(unbuilt) & {call['path'].split('?')[0] for call in transport.calls})
        self.assertFalse(transport.mutations())
        with self.assertRaises(nsg.FixedNsgError):
            nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        transport.resources.update(unbuilt)
        transport.deploy_fixed()
        nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        self.assertFalse(transport.mutations())


    def test_partial_dynamic_build_still_rejects_missing_dependencies_modified_rules_and_drift(self):
        for change in ('required-pe', 'altered-tuple', 'later-drift'):
            transport, _ = self.partial_dynamic_build()
            if change == 'required-pe':
                transport.resources.pop(transport.nw + 'privateEndpoints/pep-' + transport.stem + '-foundry-language')
            elif change == 'altered-tuple':
                child = next(child for child in transport.resources[transport.nsg_id('management')]['properties']['securityRules']
                             if child['name'] == 'allow-foundry-https-egress')
                child['properties']['destinationPortRange'] = '8443'
            else:
                reads = []
                def drift(current, identity):
                    if identity == current.nic_id:
                        reads.append(identity)
                        if len(reads) == 2:
                            current.resources[identity]['properties']['ipConfigurations'][0]['properties']['privateIPAddress'] = str(
                                ipaddress.ip_address(current.bindings['ips']['management']) + 1)
                transport.get_hook = drift
            with self.subTest(change=change), self.assertRaises(nsg.FixedNsgError):
                nsg.verify_fixed_nsg_before_deployment(self.config, transport)
            self.assertFalse(transport.mutations())


    def test_private_endpoint_subnet_requires_initial_nsg_enforcement(self):
        for policy in (None, 'Disabled', 'Enabled', 'RouteTableEnabled'):
            transport = MemoryTransport(self.config)
            subnet = next(value for value in transport.resources[transport.vnet_id]['properties']['subnets']
                          if value['id'] == transport.subnets['pep'])
            subnet['properties']['privateEndpointNetworkPolicies'] = policy
            with self.subTest(policy=policy), self.assertRaisesRegex(nsg.FixedNsgError, 'NSG enforcement'):
                nsg.read_fixed_nsg_bindings(self.config, transport)
            self.assertFalse(transport.mutations())


    def test_maintenance_storage_preserves_only_one_same_scope_defender_scanner(self):
        self.config['tenantId'] = '<ENTRA_TENANT_ID>'
        scanner_id = (f"/subscriptions/{self.config['subscriptionId']}/providers/"
                      "Microsoft.Security/dataScanners/scanner-example")
        scanner = {'tenantId': self.config['tenantId'], 'resourceId': scanner_id}
        transport = MemoryTransport(self.config)
        acl = transport.resources[transport.maintenance]['properties']['networkAcls']
        acl['resourceAccessRules'] = [scanner]
        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        self.assertEqual(acl['resourceAccessRules'], [scanner])
        for rules in ([scanner, scanner], [dict(scanner, tenantId='<OTHER_TENANT_ID>')],
                      [dict(scanner, resourceId=scanner_id.replace(self.config['subscriptionId'], '<OTHER_SUBSCRIPTION_ID>'))],
                      [dict(scanner, resourceId=scanner_id + '/child')], [dict(scanner, extra=True)]):
            acl['resourceAccessRules'] = rules
            with self.subTest(rules=rules), self.assertRaisesRegex(nsg.FixedNsgError, 'Maintenance Blob'):
                nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        self.assertFalse(transport.mutations())

    def test_maintenance_storage_rejects_public_or_key_access_and_unexpected_exceptions(self):
        for drift in ({'publicNetworkAccess': 'Enabled'}, {'allowSharedKeyAccess': True},
                      {'allowBlobPublicAccess': True}, {'supportsHttpsTrafficOnly': False},
                      {'networkAcls': {'defaultAction': 'Deny', 'bypass': 'None', 'ipv6Rules': [{'value': '2001:db8::1'}]}},
                      {'networkAcls': {'defaultAction': 'Deny', 'bypass': 'AzureServices'}}):
            transport = MemoryTransport(self.config)
            transport.resources[transport.maintenance]['properties'].update(drift)
            with self.subTest(field=list(drift)), self.assertRaisesRegex(nsg.FixedNsgError, 'Maintenance Blob'):
                nsg.verify_fixed_nsg_after_deployment(self.config, transport)
            self.assertFalse(transport.mutations())

    def test_core_can_resume_before_audit_endpoints_and_portal_terminal_rules_exist(self):
        transport = MemoryTransport(self.config)
        for group in ('management', 'pep', 'portal'):
            parent = transport.resources[transport.nsg_id(group)]
            parent['properties']['securityRules'] = [
                rule for rule in parent['properties']['securityRules']
                if 'audit-platform-blob-' not in rule['name'] and 'audit-foundry-blob-' not in rule['name']
                and 'maintenance-blob-' not in rule['name']
                and not (group == 'portal' and rule['name'] in PORTAL_TERMINAL_STAGE_RULES)]
        endpoints = {}
        for suffix in ('audit-platform-blob', 'audit-document-intelligence-blob', 'ops'):
            identity = transport.nw + 'privateEndpoints/pep-' + transport.stem + '-' + suffix
            endpoints[identity] = transport.resources.pop(identity)

        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        with self.assertRaises(nsg.FixedNsgError):
            nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        transport.resources.update(endpoints)
        with self.assertRaisesRegex(nsg.FixedNsgError, 'complete fixed NSG rule set'):
            nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        transport.deploy_fixed()
        nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        self.assertFalse(transport.mutations())

    def test_configured_certificate_subnet_is_required_at_completion(self):
        transport = MemoryTransport(self.config)
        self.config['network']['subnetPrefixes']['acme'] = '192.0.2.0/27'
        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        with self.assertRaisesRegex(nsg.FixedNsgError, 'dedicated certificate subnet is missing'):
            nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        self.assertFalse(transport.mutations())

    def test_bastion_can_be_added_and_must_match_the_owned_network_boundary(self):
        self.config['network']['subnetPrefixes']['bastion'] = '192.0.2.0/26'
        self.config['management'] = {'accessMode': 'bastion', 'bastionAllowedSourceCidrs': []}
        transport = MemoryTransport(self.config)

        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        with self.assertRaisesRegex(nsg.FixedNsgError, 'dedicated AzureBastionSubnet'):
            nsg.verify_fixed_nsg_after_deployment(self.config, transport)

        rdp_rule_name = 'allow-rdp-ingress'
        management_nsg = transport.nsg_id('management')
        management_rules = transport.resources[management_nsg]['properties']['securityRules']
        rdp_definition = nsg._fixed_catalog(rdp=True)['management']['rules'][rdp_rule_name]
        rdp_rule = transport.child(management_nsg, rdp_rule_name, nsg._definition(rdp_definition, transport.bindings))
        management_rules.append(rdp_rule)
        with self.assertRaisesRegex(nsg.FixedNsgError, 'unknown, manually modified or conflicting'):
            nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        management_rules.remove(rdp_rule)

        subnet_id = transport.vnet_id + '/subnets/AzureBastionSubnet'
        nsg_id = transport.nw + 'networkSecurityGroups/nsg-' + transport.stem + '-bastion'
        pip_id = transport.nw + 'publicIPAddresses/pip-' + transport.stem + '-bastion'
        bastion_id = transport.nw + 'bastionHosts/bas-' + transport.stem
        subnet = {'id': subnet_id, 'name': 'AzureBastionSubnet', 'properties': {
            'addressPrefix': transport.prefixes['bastion'], 'defaultOutboundAccess': False,
            'networkSecurityGroup': {'id': nsg_id},
        }}
        transport.resources[transport.vnet_id]['properties']['subnets'].append(subnet)
        defaults = transport.defaults('agw')
        for rule in defaults:
            rule['id'] = nsg_id + '/defaultSecurityRules/' + rule['name']
        manifest = nsg._catalog('bastion-rules.json')['groups']['bastion']
        rules = [transport.child(nsg_id, name, nsg._definition(rule, transport.bindings))
                 for name, rule in manifest.items() if name != 'allow-client-https-ingress']
        transport.add(nsg_id, nsg.NSG_TYPE, {'subnets': [{'id': subnet_id}], 'networkInterfaces': [],
                      'securityRules': rules, 'defaultSecurityRules': defaults})
        transport.add(pip_id, 'Microsoft.Network/publicIPAddresses', {'ipAddress': transport.bindings['ips']['firewallPublic'],
                      'publicIPAllocationMethod': 'Static', 'publicIPAddressVersion': 'IPv4'})
        transport.resources[pip_id]['sku'] = {'name': 'Standard', 'tier': 'Regional'}
        transport.add(bastion_id, 'Microsoft.Network/bastionHosts', {'enableTunneling': False, 'ipConfigurations': [
            {'properties': {'subnet': {'id': subnet_id}, 'publicIPAddress': {'id': pip_id}}},
        ]})
        bastion = transport.resources[bastion_id]
        bastion['sku'] = {'name': 'Basic'}

        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        with self.assertRaisesRegex(nsg.FixedNsgError, 'complete fixed NSG rule set'):
            nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        management_rules.append(rdp_rule)
        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        target_rule = next(rule for rule in transport.resources[nsg_id]['properties']['securityRules']
                           if rule['name'] == 'allow-management-egress')
        target_rule['properties']['destinationAddressPrefix'] = transport.prefixes['management']
        with self.assertRaisesRegex(nsg.FixedNsgError, 'Bastion NSG rule set differs'):
            nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        target_rule['properties']['destinationAddressPrefix'] = 'VirtualNetwork'
        for key in ('sourceAddressPrefix', 'destinationAddressPrefix'):
            original = rdp_rule['properties'][key]
            with self.subTest(widened=key):
                rdp_rule['properties'][key] = '*'
                with self.assertRaisesRegex(nsg.FixedNsgError, 'unknown, manually modified or conflicting'):
                    nsg.verify_fixed_nsg_before_deployment(self.config, transport)
                rdp_rule['properties'][key] = original
        for sku, tunneling in (('Standard', False), ('Basic', True)):
            with self.subTest(sku=sku, tunneling=tunneling):
                bastion['sku']['name'] = sku
                bastion['properties']['enableTunneling'] = tunneling
                with self.assertRaisesRegex(nsg.FixedNsgError, 'Basic'):
                    nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        del bastion['properties']['enableTunneling']
        nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        subnet['properties']['routeTable'] = {'id': transport.portal_route_table_id}
        with self.assertRaisesRegex(nsg.FixedNsgError, 'network boundary differs'):
            nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        self.assertFalse(transport.mutations())

    def test_public_tls_worker_private_ingress_is_scoped_to_its_dependencies(self):
        bindings = fixture_bindings(self.config)
        bindings["subnets"]["acme"] = "192.0.2.0/27"
        bindings["subnets"]["build"] = "192.0.2.32/27"
        pep = ip_network(bindings["subnets"]["pep"])
        vault, blob = str(pep[17]), str(pep[18])
        bindings["ipSets"].update(certificateVault=[vault], certificateBlob=[blob])
        groups = nsg._fixed_catalog(certificate=True, build=True)
        rules = groups["pep"]["rules"]
        policy = nsg._definition(rules["allow-acme-private-https-ingress"], bindings)
        self.assertEqual(policy["sourceAddressPrefix"], ["192.0.2.0/27"])
        destinations = [vault, blob, *bindings["ipSets"]["registry"]]
        self.assertEqual(policy["destinationAddressPrefix"], sorted(ip + "/32" for ip in destinations))
        self.assertEqual(policy["destinationPortRange"], ["443"])
        self.assertEqual(policy["protocol"], "Tcp")
        receipt_ingress = nsg._definition(rules["allow-build-certificate-blob-https-ingress"], bindings)
        receipt_egress = nsg._definition(groups["build"]["rules"]["allow-certificate-blob-https-egress"], bindings)
        for route in (receipt_ingress, receipt_egress):
            self.assertEqual(route["sourceAddressPrefix"], ["192.0.2.32/27"])
            self.assertEqual(route["destinationAddressPrefix"], [blob + "/32"])
            self.assertEqual(route["destinationPortRange"], ["443"])

    def test_build_requires_the_owned_firewall_route_and_managed_nsg(self):
        self.config["network"]["subnetPrefixes"]["build"] = "192.0.2.32/27"
        transport = MemoryTransport(self.config)
        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        table = transport.nw + "routeTables/rt-" + transport.stem + "-build"
        transport.resources[table]["properties"]["routes"][0]["properties"]["nextHopType"] = "Internet"
        with self.assertRaisesRegex(nsg.FixedNsgError, "public traffic uses the owned Firewall"):
            nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        self.assertFalse(transport.mutations())

    def test_foundry_rules_require_all_five_private_endpoint_bindings(self):
        transport = MemoryTransport(self.config)
        bindings = nsg.read_fixed_nsg_bindings(self.config, transport)
        expected = sorted(address for key in AI_ACCOUNT_SUFFIXES for address in fixture_foundry_ips(self.config, key))
        self.assertEqual(bindings['ipSets']['foundry'], expected)
        nsg.verify_fixed_nsg_before_deployment(self.config, transport)
        nsg.verify_fixed_nsg_after_deployment(self.config, transport)
        for suffix in AI_ACCOUNT_SUFFIXES.values():
            with self.subTest(suffix=suffix):
                endpoint_id = transport.nw + 'privateEndpoints/pep-' + transport.stem + '-foundry' + suffix
                endpoint = transport.resources.pop(endpoint_id)
                with self.assertRaises(nsg.FixedNsgError):
                    nsg.verify_fixed_nsg_before_deployment(self.config, transport)
                with self.assertRaises(nsg.FixedNsgError):
                    nsg.verify_fixed_nsg_after_deployment(self.config, transport)
                transport.resources[endpoint_id] = endpoint
        self.assertFalse(transport.mutations())
