"""Verify Core-owned NSG rules and their resource bindings during deployment."""
from __future__ import annotations

import copy
import ipaddress
import json
from pathlib import Path
import re
from uuid import UUID

from .aca_egress import validate_aca_route_snapshot
from .apim_naming import apim_name
from .configuration import ConfigurationError, normalize_bastion_source_cidrs
from .construction_services import MAINTENANCE, resource_rules_ok
from .foundry_accounts import AI_ACCOUNT_SUFFIXES, DOCUMENT_ACCOUNT_KEY, LANGUAGE_ACCOUNT_KEY, ai_account_location, ai_account_name
from .log_privacy import ARCHIVE_COLLECTORS, audit_storage_account_name, foundry_audit_collectors
from .key_vault_naming import (apim_vault_name, application_vault_name, intermediate_ca_vault_name,
                               public_tls_vault_name, root_ca_vault_name)
from .pii_foundation import receipt_account_name
from .registry_naming import registry_name
from .subnet_names import SUBNET_NAMES, subnet_resource_id


API = '2025-01-01'
ACA_ENVIRONMENT_API = '2025-07-01'
ROOT = Path(__file__).resolve().parents[3]
CATALOG_DIRECTORY = ROOT / 'infra/modules/network/nsg'
NSG_TYPE = 'Microsoft.Network/networkSecurityGroups'
GROUPS = ('agw', 'apim', 'pep', 'management', 'portal', 'broker')
SUFFIXES = {role: role for role in (*GROUPS, 'relay', 'index', 'pii', 'build', 'acme')}
ACA_ENVIRONMENT_SUFFIXES = {'portal': '', 'broker': '-broker', 'relay': '-audit', 'index': '-audit-index', 'pii': '-pii'}
CA_VAULT_BINDINGS = frozenset({('ipSets', 'firewallRootVault'), ('ipSets', 'firewallIntermediateVault')})
CA_ENDPOINT_BINDINGS = CA_VAULT_BINDINGS | {('ipSets', 'registry'), ('ipSets', 'certificateBlob')}
_PAIRS = (('sourcePortRange', 'sourcePortRanges'), ('destinationPortRange', 'destinationPortRanges'),
          ('sourceAddressPrefix', 'sourceAddressPrefixes'), ('destinationAddressPrefix', 'destinationAddressPrefixes'))


class FixedNsgError(RuntimeError):
    """Stop without including live configuration, ARM bodies or response URLs."""


def _catalog(name):
    try:
        value = json.loads((CATALOG_DIRECTORY / name).read_text(encoding='utf-8'))
        if not isinstance(value, dict) or not isinstance(value.get('groups'), dict): raise ValueError()
        return value
    except (OSError, ValueError):
        raise FixedNsgError('The fixed NSG manifest is invalid') from None


def _active_groups(config):
    subnet_prefixes = config['network']['subnetPrefixes']
    groups = GROUPS if 'broker' in subnet_prefixes else GROUPS[:-1]
    if 'relay' in subnet_prefixes:
        groups += ('relay', 'index')
    if 'pii' in subnet_prefixes:
        groups += ('pii',)
    if 'build' in subnet_prefixes:
        groups += ('build',)
    return groups


def _fixed_catalog(*, certificate=False, audit=False, firewall_ca=False, rdp=False, build=False, pii=False):
    groups = _catalog('core-rules.json')['groups']
    if not firewall_ca:
        del groups['pep']['rules']['allow-inspection-https-ingress']
    if not rdp:
        del groups['management']['rules']['allow-rdp-ingress']
    additions = []
    if pii:
        groups['pii'] = {'suffix': 'pii', 'rules': {}}
        additions.append('pii-rules.json')
    if build:
        groups['build'] = {'suffix': 'build', 'rules': {}}
        additions.append('build-rules.json')
    if certificate:
        additions.append('certificate-rules.json')
    if audit:
        # The audit path selects its own ingress source and first-hop destination.
        del groups['agw']['rules']['allow-apim-https-egress']
        del groups['apim']['rules']['allow-firewall-https-ingress']
        del groups['apim']['rules']['allow-management-https-ingress']
        del groups['management']['rules']['allow-apim-https-egress']
        groups['relay'] = {'suffix': 'relay', 'rules': {}}
        groups['index'] = {'suffix': 'index', 'rules': {}}
        additions.append('audit-rules.json')
    for manifest in additions:
        for key, rules in _catalog(manifest)['groups'].items():
            if not build:
                rules = {name: rule for name, rule in rules.items() if 'subnet:build' not in rule['source']}
            if not rules:
                continue
            if key not in groups or groups[key]['rules'].keys() & rules.keys():
                raise FixedNsgError('An NSG manifest overlaps the fixed rules')
            groups[key]['rules'].update(rules)
    return groups


def _rdp_sources(config, prefixes):
    if 'bastion' in prefixes:
        return [prefixes['bastion']]
    return config.get('management', {}).get('rdpSourceCidrs', [])


def _scope(config):
    try:
        if not isinstance(config['subscriptionId'], str): raise ValueError()
        UUID(config['subscriptionId'])
        stem = config['resourceStem']
        for value in (stem, *config['resourceGroupNames'].values()):
            if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._()-]{0,79}', value): raise ValueError()
        if any(not isinstance(config[k], str) or not config[k] for k in ('productName', 'environmentName', 'location')):
            raise ValueError()
        prefixes = {key: str(ipaddress.ip_network(config['network']['subnetPrefixes'][key], strict=True))
                    for key in (*_active_groups(config), 'firewall')}
        certificate = config['network']['subnetPrefixes'].get('acme')
        if certificate is not None:
            prefix = ipaddress.ip_network(certificate, strict=True)
            if prefix.prefixlen > 27:
                raise ValueError()
            prefixes['acme'] = str(prefix)
        ca = config['network']['subnetPrefixes'].get('inspection')
        if ca is not None:
            prefix = ipaddress.ip_network(ca, strict=True)
            if prefix.prefixlen != 27:
                raise ValueError()
            prefixes['inspection'] = str(prefix)
        bastion = config['network']['subnetPrefixes'].get('bastion')
        if bastion is not None:
            prefix = ipaddress.ip_network(bastion, strict=True)
            if prefix.prefixlen > 26:
                raise ValueError()
            prefixes['bastion'] = str(prefix)
        if any(ipaddress.ip_network(v).version != 4 for v in prefixes.values()): raise ValueError()
        expected = {key: '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + config['resourceGroupNames'][key]
                    for key in ('nw', 'svc', 'maint', 'monitor')}
        apim_name(config)
        return expected, stem, prefixes
    except (AttributeError, KeyError, TypeError, ValueError):
        raise FixedNsgError('Fixed NSG validation requires a verified deployment scope') from None


def _request(transport, identity, *, api=API):
    try:
        result = transport.request('GET', identity + '?api-version=' + api)
    except Exception:
        raise FixedNsgError('Could not read the owned NSG resource') from None
    if not isinstance(result, dict) or type(result.get('statusCode')) is not int or result['statusCode'] not in (200, 404):
        raise FixedNsgError('Could not verify the NSG resource response')
    return result


def _identity(body, identity, kind, config, *, location=None, tags=True, state=True, pending=False):
    expected_tags = {'azd-product': config['productName'], 'azd-env-name': config['environmentName']}
    if (not isinstance(body, dict) or str(body.get('id', '')).casefold() != identity.casefold()
            or str(body.get('name', '')).casefold() != identity.rsplit('/', 1)[-1].casefold()
            or str(body.get('type', '')).casefold() != kind.casefold()
            or not isinstance(body.get('location'), str)
            or body['location'].replace(' ', '').casefold() != (location or config['location']).replace(' ', '').casefold()
            or not isinstance(body.get('properties'), dict)
            or tags and (not isinstance(body.get('tags'), dict)
                         or any(body['tags'].get(k) != v for k, v in expected_tags.items()))):
        raise FixedNsgError('NSG validation resource ownership, identity or location is unverified')
    if state and body['properties'].get('provisioningState') not in (('Succeeded', 'Updating') if pending else ('Succeeded',)):
        raise FixedNsgError('NSG validation resource has an unresolved operation')
    return body


def _read(config, transport, identity, kind, *, required=True, api=API, **options):
    response = _request(transport, identity, api=api)
    if response['statusCode'] == 404:
        if required: raise FixedNsgError('A required owned network resource is unavailable')
        return None
    return _identity(response.get('body'), identity, kind, config, **options)


def _ref(value):
    return str(value.get('id', '')).casefold() if isinstance(value, dict) else ''


def _address(value, prefix=None):
    try:
        ip = ipaddress.ip_address(value)
        if ip.version != 4 or prefix and ip not in ipaddress.ip_network(prefix): raise ValueError()
        return str(ip)
    except (TypeError, ValueError):
        raise FixedNsgError('An owned resource address is outside its expected subnet') from None


def _properties(rule):
    if not isinstance(rule, dict) or not isinstance(rule.get('properties'), dict):
        raise FixedNsgError('NSG child conditions are unavailable')
    p = copy.deepcopy(rule['properties'])
    p.pop('provisioningState', None)
    description = p.pop('description', None)
    if description is not None and (not isinstance(description, str) or len(description) > 140):
        raise FixedNsgError('NSG child description is malformed')
    for one, many in _PAIRS:
        if p.get(many) == []: p.pop(many)
        if one in p and p[one] in (None, ''): p.pop(one)
        if (one in p) == (many in p): raise FixedNsgError('NSG child conditions are ambiguous')
        values = p.pop(many) if many in p else [p.pop(one)]
        if (not isinstance(values, list) or not values
                or any(not isinstance(v, str) or not v for v in values) or len(values) != len(set(values))):
            raise FixedNsgError('NSG child address or port set is malformed')
        if one in ('sourceAddressPrefix', 'destinationAddressPrefix'):
            values = [_canonical_service_tag(value) for value in values]
            if len(values) != len(set(values)):
                raise FixedNsgError('NSG child address set is malformed')
        p[one] = sorted(values)
    if isinstance(p.get('protocol'), str): p['protocol'] = p['protocol'].capitalize()
    expected = {'priority', 'direction', 'access', 'protocol', *[one for one, _ in _PAIRS]}
    if (set(p) != expected or p['direction'] not in ('Inbound', 'Outbound') or p['access'] not in ('Allow', 'Deny')
            or p['protocol'] not in ('Tcp', 'Udp', '*') or type(p['priority']) is not int):
        raise FixedNsgError('NSG child has unsupported or incomplete conditions')
    return p


def _inventory(parent):
    if parent is None: return {}
    if parent['properties'].get('flushConnection', False) is not False:
        raise FixedNsgError('NSG connection flushing is not permitted')
    rules = parent['properties'].get('securityRules')
    if not isinstance(rules, list): raise FixedNsgError('NSG child inventory is unavailable')
    result = {}; priorities = set()
    for rule in rules:
        name = rule.get('name') if isinstance(rule, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}', name) or name.casefold() in result:
            raise FixedNsgError('NSG child identities are ambiguous')
        expected_id = parent['id'] + '/securityRules/' + name
        if (not isinstance(rule.get('properties'), dict)
                or str(rule.get('id', '')).casefold() != expected_id.casefold()
                or str(rule.get('type', '')).casefold() != (NSG_TYPE + '/securityRules').casefold()
                or rule['properties'].get('provisioningState') != 'Succeeded'):
            raise FixedNsgError('NSG child identity or completion state is unverified')
        p = _properties(rule); identity = p['direction'], p['priority']
        if not 100 <= p['priority'] <= 4096 or identity in priorities:
            raise FixedNsgError('NSG child priorities are ambiguous')
        priorities.add(identity); result[name.casefold()] = rule
    return result


def _defaults(parent):
    if parent is None: return
    defaults = parent['properties'].get('defaultSecurityRules')
    if not isinstance(defaults, list): raise FixedNsgError('Azure NSG default rules are unavailable')
    expected = (
        ('AllowVnetInBound', 'Inbound', 65000, 'Allow', 'VirtualNetwork', 'VirtualNetwork'),
        ('AllowAzureLoadBalancerInBound', 'Inbound', 65001, 'Allow', 'AzureLoadBalancer', '*'),
        ('DenyAllInBound', 'Inbound', 65500, 'Deny', '*', '*'),
        ('AllowVnetOutBound', 'Outbound', 65000, 'Allow', 'VirtualNetwork', 'VirtualNetwork'),
        ('AllowInternetOutBound', 'Outbound', 65001, 'Allow', '*', 'Internet'),
        ('DenyAllOutBound', 'Outbound', 65500, 'Deny', '*', '*'))
    if len(defaults) != len(expected): raise FixedNsgError('Azure NSG default rule inventory differs')
    for name, direction, priority, access, source, destination in expected:
        match = [r for r in defaults if isinstance(r, dict) and str(r.get('name', '')).casefold() == name.casefold()]
        properties = {'priority': priority, 'direction': direction, 'access': access, 'protocol': '*',
                      'sourcePortRange': ['*'], 'destinationPortRange': ['*'],
                      'sourceAddressPrefix': [source], 'destinationAddressPrefix': [destination]}
        if (len(match) != 1 or _properties(match[0]) != properties or _ref(match[0])
                != (parent['id'] + '/defaultSecurityRules/' + name).casefold()):
            raise FixedNsgError('Azure NSG default rules cannot be verified')


def _parents(config, transport, *, pending=False):
    groups, stem, _ = _scope(config)
    parents = {}
    for key in _active_groups(config):
        identity = groups['nw'] + '/providers/' + NSG_TYPE + '/nsg-' + stem + '-' + SUFFIXES[key]
        parents[key] = _read(config, transport, identity, NSG_TYPE, required=False, pending=pending)
        if not pending:
            _inventory(parents[key]); _defaults(parents[key])
    return parents


def _verify_group(config, transport, identity, module):
    response = _request(transport, identity, api='2024-03-01'); body = response.get('body')
    if (response['statusCode'] != 200 or not isinstance(body, dict) or _ref(body) != identity.casefold()
            or not isinstance(body.get('tags'), dict) or body['tags'].get('module') != module
            or any(body['tags'].get(k) != config[v] for k, v in (('azd-product', 'productName'), ('azd-env-name', 'environmentName')))):
        raise FixedNsgError('Network resource group ownership is unverified')


def _verify_bastion(config, transport, subnets, nw, stem, prefixes, *, required):
    candidates = [item for item in subnets if isinstance(item, dict)
                  and str(item.get('name', '')).casefold() == 'azurebastionsubnet']
    if 'bastion' not in prefixes:
        if candidates:
            raise FixedNsgError('Remove the owned Bastion path before switching to private management')
        return False
    if len(candidates) > 1 or required and not candidates:
        raise FixedNsgError('The dedicated AzureBastionSubnet is not present once as configured')

    subnet_id = nw + 'virtualNetworks/vnet-' + stem + '/subnets/AzureBastionSubnet'
    nsg_id = nw + NSG_TYPE.removeprefix('Microsoft.Network/') + '/nsg-' + stem + '-bastion'
    public_ip_id = nw + 'publicIPAddresses/pip-' + stem + '-bastion'
    bastion_id = nw + 'bastionHosts/bas-' + stem
    nsg = _read(config, transport, nsg_id, NSG_TYPE, required=required)
    if candidates:
        subnet = candidates[0]
        properties = subnet.get('properties') or {}
        if (nsg is None or _ref(subnet) != subnet_id.casefold()
                or (properties.get('addressPrefixes') or [properties.get('addressPrefix')]) != [prefixes['bastion']]
                or _ref(properties.get('networkSecurityGroup')) != nsg_id.casefold()
                or properties.get('defaultOutboundAccess') is not False
                or any(properties.get(key) for key in ('routeTable', 'natGateway', 'delegations',
                    'privateEndpoints', 'serviceEndpoints', 'serviceEndpointPolicies'))):
            raise FixedNsgError('The owned AzureBastionSubnet network boundary differs')
    if nsg is not None:
        properties = nsg['properties']
        if (properties.get('networkInterfaces') or
                [_ref(item) for item in properties.get('subnets') or []] != ([subnet_id.casefold()] if candidates else [])):
            raise FixedNsgError('The Bastion NSG is associated outside its expected subnet')
        _verify_bastion_nsg(config, nsg, require_complete=required)

    pip = _read(config, transport, public_ip_id, 'Microsoft.Network/publicIPAddresses', required=required)
    if pip is not None:
        properties = pip['properties']
        sku = pip.get('sku') or {}
        _address(properties.get('ipAddress'))
        if (sku.get('name') != 'Standard' or sku.get('tier') != 'Regional'
                or properties.get('publicIPAllocationMethod') != 'Static'
                or properties.get('publicIPAddressVersion') != 'IPv4'):
            raise FixedNsgError('The owned Bastion public IP is not Standard Regional static IPv4')

    bastion = _read(config, transport, bastion_id, 'Microsoft.Network/bastionHosts', required=required)
    if bastion is not None:
        host_properties = bastion['properties']
        configuration = host_properties.get('ipConfigurations') or []
        properties = configuration[0].get('properties', {}) if len(configuration) == 1 else {}
        tunneling = host_properties.get('enableTunneling')
        if ((bastion.get('sku') or {}).get('name') != 'Basic'
                or (tunneling is not None and tunneling is not False)):
            raise FixedNsgError('The owned Bastion must use Basic with native client tunneling disabled')
        if (not candidates or pip is None
                or _ref(properties.get('subnet')) != subnet_id.casefold()
                or _ref(properties.get('publicIPAddress')) != public_ip_id.casefold()):
            raise FixedNsgError('The owned Bastion public IP or subnet binding differs')
    return bool(candidates)


def _verify_bastion_nsg(config, nsg, *, require_complete):
    current = _inventory(nsg)
    _defaults(nsg)
    expected = _catalog('bastion-rules.json')['groups']['bastion']
    name = 'allow-client-https-ingress'
    desired = config['management']['bastionAllowedSourceCidrs']
    approved = desired
    if not require_complete and name in current:
        # An approved source-list edit can be applied by the full NSG deployment.
        # Only the sources of this exact HTTPS rule can differ before reapply.
        try:
            approved = normalize_bastion_source_cidrs(_properties(current[name])['sourceAddressPrefix'])
        except ConfigurationError:
            raise FixedNsgError('The prior Bastion HTTPS source list is unsafe') from None
    if not approved:
        expected.pop(name)
    bindings = {'cidrs': {'bastionClients': approved}, 'subnets': config['network']['subnetPrefixes']}
    for key, rule in current.items():
        if key not in expected or _properties(rule) != _definition(expected[key], bindings):
            raise FixedNsgError('The owned Bastion NSG rule set differs')
    if require_complete and current.keys() != expected.keys():
        raise FixedNsgError('The fixed Bastion NSG rule set is incomplete')


def _verify_firewall_egress_path(config, transport, subnet, *, role):
    groups, stem, prefixes = _scope(config)
    network = groups['nw'] + '/providers/Microsoft.Network/'
    route_table_id = network + 'routeTables/rt-' + stem + '-' + SUFFIXES.get(role, role)
    if (_ref(subnet.get('routeTable')) != route_table_id.casefold()
            or subnet.get('defaultOutboundAccess') is not False or subnet.get('natGateway')
            or subnet.get('serviceEndpoints') not in (None, [])
            or subnet.get('serviceEndpointPolicies') not in (None, [])):
        raise FixedNsgError('The subnet egress boundary does not match the fixed Firewall route')
    firewall = _read(config, transport, network + 'azureFirewalls/afw-' + stem,
                     'Microsoft.Network/azureFirewalls')['properties']
    expected_subnet = subnet_resource_id(config, 'firewall')
    ip_configs = firewall.get('ipConfigurations')
    if (not isinstance(ip_configs, list) or len(ip_configs) != 1 or not isinstance(ip_configs[0], dict)
            or not isinstance(ip_configs[0].get('properties'), dict)
            or _ref(ip_configs[0]['properties'].get('subnet')) != expected_subnet.casefold()
            or _ref(firewall.get('firewallPolicy')) != (network + 'firewallPolicies/afwp-' + stem).casefold()):
        raise FixedNsgError('The egress Firewall ownership and subnet are unverified')
    firewall_ip = _address(ip_configs[0]['properties'].get('privateIPAddress'), prefixes['firewall'])
    table = _read(config, transport, route_table_id, 'Microsoft.Network/routeTables')['properties']
    if table.get('disableBgpRoutePropagation') is not True:
        raise FixedNsgError('The isolated route table must disable BGP propagation')
    try:
        if not isinstance(table.get('routes'), list) or len(table['routes']) != 1:
            raise ValueError()
        validate_aca_route_snapshot(table.get('routes'), prefixes['firewall'], prefixes['agw'],
                                    firewall_ip=firewall_ip, require_default=True)
    except ValueError:
        raise FixedNsgError('The route table does not prove that public traffic uses the owned Firewall') from None


def _verify_firewall_ca_subnet(config, raw_subnets, nw, stem, prefixes, *, required):
    matches = [subnet for subnet in raw_subnets if isinstance(subnet, dict)
               and str(subnet.get('name', '')).casefold() == SUBNET_NAMES['inspection'].casefold()]
    if not matches and not required:
        return False
    if len(matches) != 1 or 'inspection' not in prefixes:
        raise FixedNsgError('The dedicated Firewall CA subnet differs from the deployment scope')
    subnet = matches[0]
    p = subnet.get('properties')
    if (not isinstance(p, dict) or _ref(subnet) != subnet_resource_id(config, 'inspection').casefold()
            or (p.get('addressPrefixes') or [p.get('addressPrefix')]) != [prefixes['inspection']]
            or _ref(p.get('networkSecurityGroup')) != (nw + 'networkSecurityGroups/nsg-' + stem + '-inspection').casefold()
            or _ref(p.get('routeTable')) != (nw + 'routeTables/rt-' + stem + '-inspection').casefold()
            or _ref(p.get('natGateway')) != (nw + 'natGateways/ng-' + stem + '-firewall-ca').casefold()
            or p.get('defaultOutboundAccess') is not False):
        raise FixedNsgError('The dedicated Firewall CA subnet differs from the deployment scope')
    return True


def _shared_pe_targets(service_prefix, stem):
    return {
        'registry': ('acr', service_prefix + 'Microsoft.ContainerRegistry/registries/' + registry_name(stem),
                     ['registry'], 'Microsoft.ContainerRegistry/registries', '2023-07-01'),
        'certificateBlob': ('certificate-blob', service_prefix + 'Microsoft.Storage/storageAccounts/st'
                            + stem.replace('-', '') + 'cert', ['blob'], 'Microsoft.Storage/storageAccounts', '2025-01-01'),
        'firewallRootVault': ('kv-rca', service_prefix + 'Microsoft.KeyVault/vaults/' + root_ca_vault_name(stem),
                             ['vault'], 'Microsoft.KeyVault/vaults', '2026-02-01'),
        'firewallIntermediateVault': ('kv-ica', service_prefix + 'Microsoft.KeyVault/vaults/' + intermediate_ca_vault_name(stem),
                                     ['vault'], 'Microsoft.KeyVault/vaults', '2026-02-01'),
    }


def _pii_subnet_pending(parents):
    """VNet 更新前に並行作成される、未関連付けの PII 用 NSG と静的規則だけを許容する。"""
    parent = parents['pii']
    if parent and any(parent['properties'].get(key) not in (None, []) for key in ('subnets', 'networkInterfaces')):
        return False
    groups = _catalog('pii-rules.json')['groups']
    if any(_inventory(parents[key]).keys() & groups[key].keys() for key in ('apim', 'pep')):
        return False
    static = {name for name, rule in groups['pii'].items()
              if rule['access'] == 'Allow'
              and all(value.startswith(('subnet:', 'tag:')) for value in rule['source'] + rule['destination'])}
    # 規則名だけで通さず、呼び出し元の verify_fixed_nsg_inventory で各値も照合する。
    return _inventory(parent).keys() <= static


def read_fixed_nsg_bindings(config, transport, *, permit_unassociated_portal=False, permit_pending_bindings=False,
                            _required_bindings=None):
    """Read and verify resource identities, subnet links, PE targets and all NIC IPs."""
    if type(permit_unassociated_portal) is not bool or type(permit_pending_bindings) is not bool:
        raise FixedNsgError('The internal NSG binding phase is invalid')
    nsg_groups = _active_groups(config)
    allowed_bindings = {('ips', key) for key in ('firewallPublic', 'appGatewayPublic', 'apim', 'portal', 'broker', 'relay', 'pii', 'management')}
    allowed_bindings.update(('ipSets', key) for key in
                            ('foundry', 'piiLanguage', 'piiCreative', 'piiReceipts', 'keyVault', 'apimKeyVault', 'registry', 'sql', 'auditPlatformBlob', 'auditFoundryBlob',
                             'certificateVault', 'certificateBlob', 'auditEventHub', 'maintenanceBlob'))
    allowed_bindings |= CA_VAULT_BINDINGS
    if (_required_bindings is not None and (not isinstance(_required_bindings, frozenset)
                                           or not _required_bindings <= allowed_bindings)):
        raise FixedNsgError('The internal partial-build binding inventory is invalid')
    def required(kind, key):
        return _required_bindings is None or (kind, key) in _required_bindings
    groups, stem, prefixes = _scope(config)
    ca_prelude = (permit_pending_bindings and _required_bindings is not None
                  and bool(_required_bindings & CA_VAULT_BINDINGS) and _required_bindings <= CA_ENDPOINT_BINDINGS)
    for key in ('nw', 'svc') if ca_prelude else groups:
        _verify_group(config, transport, groups[key], key)
    nw = groups['nw'] + '/providers/Microsoft.Network/'
    service_prefix = groups['svc'] + '/providers/'
    shared_targets = _shared_pe_targets(service_prefix, stem)
    vnet_id = nw + 'virtualNetworks/vnet-' + stem
    vnet = _read(config, transport, vnet_id, 'Microsoft.Network/virtualNetworks')
    dhcp = vnet['properties'].get('dhcpOptions', {})
    if not isinstance(dhcp, dict) or dhcp.get('dnsServers') not in (None, []):
        raise FixedNsgError('Fixed initial NSG rules require live Azure-provided VNet DNS')
    raw_subnets = vnet['properties'].get('subnets')
    if not isinstance(raw_subnets, list):
        raise FixedNsgError('The owned VNet subnet inventory differs')
    firewall_ca_present = _verify_firewall_ca_subnet(config, raw_subnets, nw, stem, prefixes,
        required=ca_prelude or ('inspection' in prefixes and not permit_pending_bindings))
    if ca_prelude:
        pep_id = subnet_resource_id(config, 'pep')
        matches = [subnet for subnet in raw_subnets if _ref(subnet) == pep_id.casefold()]
        p = matches[0].get('properties') if len(matches) == 1 else None
        if (not isinstance(p, dict) or (p.get('addressPrefixes') or [p.get('addressPrefix')]) != [prefixes['pep']]
                or p.get('privateEndpointNetworkPolicies') != 'NetworkSecurityGroupEnabled'
                or _ref(p.get('networkSecurityGroup')) != (nw + 'networkSecurityGroups/nsg-' + stem + '-pep').casefold()):
            raise FixedNsgError('The CA prelude requires the owned Private Endpoint subnet and NSG')
        sets = _read_private_endpoint_sets(config, transport, nw, stem, pep_id, prefixes['pep'], shared_targets,
                                          required=required)
        return {'subnets': prefixes, 'ips': {}, 'ipSets': sets, 'location': config['location']}
    if not firewall_ca_present:
        prefixes.pop('inspection', None)
    bastion_present = _verify_bastion(config, transport, raw_subnets, nw, stem, prefixes,
                                      required='bastion' in prefixes and not permit_pending_bindings)
    if not bastion_present:
        prefixes.pop('bastion', None)
    policy = _read(config, transport, nw + 'firewallPolicies/afwp-' + stem, 'Microsoft.Network/firewallPolicies')
    dns = policy['properties'].get('dnsSettings', {})
    if (not isinstance(dns, dict) or dns.get('servers') not in (None, []) or dns.get('enableProxy') is not True):
        raise FixedNsgError('Fixed initial NSG rules require live Azure-provided Firewall DNS and its proxy')
    certificate_name = SUBNET_NAMES['acme'].casefold()
    certificate_subnets = [subnet for subnet in raw_subnets if isinstance(subnet, dict)
                           and str(subnet.get('name', '')).casefold() == certificate_name]
    parents = _parents(config, transport)
    found = {str(subnet.get('name', '')).casefold() for subnet in raw_subnets if isinstance(subnet, dict)}
    subnet_groups = tuple(key for key in nsg_groups
        if not (permit_pending_bindings and key in ('broker', 'relay', 'index', 'pii', 'build')
                and SUBNET_NAMES[key].casefold() not in found
                and (_pii_subnet_pending(parents) if key == 'pii' else not _inventory(parents[key]))))
    if (len(certificate_subnets) > 1
            or len(raw_subnets) != len(subnet_groups) + 1 + len(certificate_subnets) + firewall_ca_present + bastion_present):
        raise FixedNsgError('The owned VNet subnet inventory differs')
    if certificate_subnets:
        certificate = certificate_subnets[0]
        p = certificate.get('properties')
        certificate_nsg = nw + NSG_TYPE.removeprefix('Microsoft.Network/') + '/nsg-' + stem + '-acme'
        certificate_route = nw + 'routeTables/rt-' + stem + '-acme'
        if (not isinstance(p, dict) or 'acme' not in prefixes
                or _ref(certificate) != subnet_resource_id(config, 'acme').casefold()
                or (p.get('addressPrefixes') or [p.get('addressPrefix')]) != [prefixes['acme']]
                or _ref(p.get('networkSecurityGroup')) != certificate_nsg.casefold()
                or _ref(p.get('routeTable')) != certificate_route.casefold()
                or p.get('defaultOutboundAccess') is not False):
            raise FixedNsgError('The dedicated certificate subnet does not match the deployment scope')
        if not permit_unassociated_portal:
            _verify_firewall_egress_path(config, transport, p, role='acme')
    else:
        # The certificate subnet can be absent during initial provisioning.
        prefixes.pop('acme', None)
    subnet_ids = {}
    for key in (*subnet_groups, 'firewall'):
        name = SUBNET_NAMES[key].casefold()
        identity = subnet_resource_id(config, key)
        matches = [s for s in raw_subnets if isinstance(s, dict) and str(s.get('name', '')).casefold() == name]
        if len(matches) != 1 or _ref(matches[0]) != identity.casefold(): raise FixedNsgError('The owned subnet identity differs')
        p = matches[0].get('properties')
        if not isinstance(p, dict): raise FixedNsgError('The owned subnet properties are unavailable')
        address_prefixes = p.get('addressPrefixes') or ([p['addressPrefix']] if p.get('addressPrefix') else [])
        if address_prefixes != [prefixes[key]]: raise FixedNsgError('The owned subnet CIDR differs')
        if key == 'pep' and p.get('privateEndpointNetworkPolicies') != 'NetworkSecurityGroupEnabled':
            raise FixedNsgError('The initial Private Endpoint subnet NSG enforcement policy differs')
        if key == 'pii':
            delegations = p.get('delegations')
            if p.get('defaultOutboundAccess') is not False:
                raise FixedNsgError('The PII subnet must disable default outbound access')
            if (not isinstance(delegations, list) or len(delegations) != 1
                    or not isinstance(delegations[0], dict) or not isinstance(delegations[0].get('properties'), dict)
                    or delegations[0]['properties'].get('serviceName') != 'Microsoft.App/environments'):
                raise FixedNsgError('The PII subnet must be delegated exclusively to Container Apps')
        if key in ('broker', 'relay', 'index', 'pii', 'build') and _ref(p.get('routeTable')) != (nw + 'routeTables/rt-' + stem + '-' + SUFFIXES[key]).casefold():
            raise FixedNsgError('The dedicated ' + key.title() + ' subnet route table differs')
        if key in ('relay', 'index', 'pii', 'build') and not permit_pending_bindings:
            _verify_firewall_egress_path(config, transport, p, role=key)
        associated = _ref(p.get('networkSecurityGroup'))
        if key == 'firewall':
            if associated: raise FixedNsgError('AzureFirewallSubnet must not have a customer NSG')
        else:
            parent = parents[key]
            transitional = (key == 'portal' and permit_unassociated_portal and parent is not None
                            and not associated and parent['properties'].get('subnets') in (None, []))
            if key == 'portal' and parent is None and not associated: pass
            elif transitional: pass
            elif parent is None or associated != parent['id'].casefold(): raise FixedNsgError('The owned subnet NSG association differs')
            if parent:
                references = parent['properties'].get('subnets')
                if (not transitional and (not isinstance(references, list) or len(references) != 1 or _ref(references[0]) != identity.casefold())
                        or parent['properties'].get('networkInterfaces') not in (None, [])):
                    raise FixedNsgError('The owned NSG is associated outside its subnet')
        subnet_ids[key] = identity
    ips = {}
    for key, name in (('firewallPublic', 'pip-afw-'), ('appGatewayPublic', 'pip-agw-')):
        if not required('ips', key): continue
        public = _read(config, transport, nw + 'publicIPAddresses/' + name + stem, 'Microsoft.Network/publicIPAddresses')
        if public['properties'].get('publicIPAllocationMethod') != 'Static': raise FixedNsgError('The owned public IP allocation differs')
        ips[key] = _address(public['properties'].get('ipAddress'))
    service_prefix = groups['svc'] + '/providers/'
    if required('ips', 'apim'):
        apim_id = service_prefix + 'Microsoft.ApiManagement/service/' + apim_name(config)
        apim = _read(config, transport, apim_id, 'Microsoft.ApiManagement/service', api='2024-05-01')
        p = apim['properties']; addresses = p.get('privateIPAddresses')
        if (p.get('virtualNetworkType') != 'Internal' or not isinstance(p.get('virtualNetworkConfiguration'), dict)
                or str(p['virtualNetworkConfiguration'].get('subnetResourceId', '')).casefold() != subnet_ids['apim'].casefold()
                or not isinstance(addresses, list) or not addresses): raise FixedNsgError('The owned APIM network differs')
        checked = [_address(v, prefixes['apim']) for v in addresses]
        if len(set(checked)) != len(checked): raise FixedNsgError('The owned APIM address inventory is ambiguous')
        ips['apim'] = checked[0]
    for key, suffix in ACA_ENVIRONMENT_SUFFIXES.items():
        if key not in subnet_groups or not required('ips', key): continue
        # Use the API that returns publicNetworkAccess for internal ACA environments.
        group = groups['monitor' if key == 'index' else 'svc']
        environment = _read(config, transport, group + '/providers/Microsoft.App/managedEnvironments/cae-' + stem + suffix,
                            'Microsoft.App/managedEnvironments', api=ACA_ENVIRONMENT_API)
        configuration = environment['properties'].get('vnetConfiguration')
        if (not isinstance(configuration, dict) or configuration.get('internal') is not True
                or str(configuration.get('infrastructureSubnetId', '')).casefold() != subnet_ids[key].casefold()):
            raise FixedNsgError('The owned ACA environment subnet differs')
        if key in ('broker', 'relay', 'index', 'pii') and environment['properties'].get('publicNetworkAccess') != 'Disabled':
            raise FixedNsgError('The ' + key.title() + ' ACA environment does not have public access disabled')
        ips[key] = _address(environment['properties'].get('staticIp'), prefixes[key])
    if required('ips', 'management'):
        vm_id = groups['maint'] + '/providers/Microsoft.Compute/virtualMachines/vm-' + stem + '-management'
        vm = _read(config, transport, vm_id, 'Microsoft.Compute/virtualMachines', api='2024-07-01')
        nic_id = groups['maint'] + '/providers/Microsoft.Network/networkInterfaces/nic-' + stem + '-management'
        nics = vm['properties'].get('networkProfile', {}).get('networkInterfaces')
        if not isinstance(nics, list) or len(nics) != 1 or _ref(nics[0]) != nic_id.casefold():
            raise FixedNsgError('The owned management VM NIC differs')
        nic = _read(config, transport, nic_id, 'Microsoft.Network/networkInterfaces')
        configurations = nic['properties'].get('ipConfigurations')
        if (not isinstance(configurations, list) or len(configurations) != 1
                or _ref(nic['properties'].get('virtualMachine')) != vm_id.casefold()):
            raise FixedNsgError('The owned management NIC configuration differs')
        primary = configurations[0].get('properties', {})
        if _ref(primary.get('subnet')) != subnet_ids['management'].casefold() or primary.get('publicIPAddress'):
            raise FixedNsgError('The owned management NIC subnet or public exposure differs')
        ips['management'] = _address(primary.get('privateIPAddress'), prefixes['management'])
    foundry_type = 'Microsoft.CognitiveServices/accounts'
    targets = {
        **{key: ('foundry' + suffix, service_prefix + foundry_type + '/' + ai_account_name(stem, key),
                 ['account'], foundry_type, '2025-06-01')
           for key, suffix in AI_ACCOUNT_SUFFIXES.items()},
        'keyVault': ('kv', service_prefix + 'Microsoft.KeyVault/vaults/' + application_vault_name(stem),
                     ['vault'], 'Microsoft.KeyVault/vaults', '2024-11-01'),
        'apimKeyVault': ('kv-api', service_prefix + 'Microsoft.KeyVault/vaults/' + apim_vault_name(stem),
                         ['vault'], 'Microsoft.KeyVault/vaults', '2024-11-01'),
        'registry': shared_targets['registry'],
        'sql': ('sql', service_prefix+'Microsoft.Sql/servers/sql-'+stem, ['sqlServer'], 'Microsoft.Sql/servers', '2023-08-01'),
        'maintenanceBlob': ('ops', groups['maint'] + '/providers/Microsoft.Storage/storageAccounts/st'
                            + stem.replace('-', '') + 'ops', ['blob'], 'Microsoft.Storage/storageAccounts', '2025-01-01'),
        'piiReceipts': ('pii-receipts', service_prefix + 'Microsoft.DocumentDB/databaseAccounts/' + receipt_account_name(stem),
                        ['Sql'], 'Microsoft.DocumentDB/databaseAccounts', '2024-11-15'),
    }
    if 'relay' in subnet_groups:
        targets['auditEventHub'] = ('audit-event-hub', groups['monitor']
            + '/providers/Microsoft.EventHub/namespaces/evhns-' + stem + '-audit',
            ['namespace'], 'Microsoft.EventHub/namespaces', '2024-01-01')
    audit_collectors = {'auditPlatformBlob': 'collectPlatform', 'auditFoundryBlob': 'collectDocumentIntelligence'}
    storage_prefix = groups['monitor'] + '/providers/Microsoft.Storage/storageAccounts/'
    for key, collector in audit_collectors.items():
        targets[key] = (ARCHIVE_COLLECTORS[collector]['endpointSuffix'],
                        storage_prefix + audit_storage_account_name(stem, collector,
                                                                    document_region=config['documentIntelligenceLocation']),
                        ['blob'], 'Microsoft.Storage/storageAccounts', '2023-05-01')
    extra_archives = foundry_audit_collectors(config)
    for archive in extra_archives:
        targets[archive['key']] = (archive['endpointSuffix'], storage_prefix + archive['name'],
                                   ['blob'], 'Microsoft.Storage/storageAccounts', '2023-05-01')
    archive_locations = {'auditFoundryBlob': config['documentIntelligenceLocation'],
                         **{archive['key']: archive['location'] for archive in extra_archives}}
    if 'acme' in prefixes:
        targets.update({
            'certificateVault': ('kv-tls', service_prefix + 'Microsoft.KeyVault/vaults/'
                                 + public_tls_vault_name(stem), ['vault'], 'Microsoft.KeyVault/vaults', '2024-11-01'),
            'certificateBlob': shared_targets['certificateBlob'],
        })
    if 'inspection' in prefixes:
        targets.update({key: shared_targets[key] for key in ('firewallRootVault', 'firewallIntermediateVault', 'certificateBlob')})
    sets = _read_private_endpoint_sets(config, transport, nw, stem, subnet_ids['pep'], prefixes['pep'], targets,
         required=required, permit_pending_bindings=permit_pending_bindings and _required_bindings is None,
         archive_locations=archive_locations)
    if extra_archives:
        archive_ips = [sets.pop(key, None) for key in archive_locations]
        if all(archive_ips):
            sets['auditFoundryBlob'] = sorted(ip for addresses in archive_ips for ip in addresses)
    if 'pii' in subnet_groups and 'foundryCreative' in sets:
        sets['piiCreative'] = sets['foundryCreative']
    if LANGUAGE_ACCOUNT_KEY in sets:
        sets['piiLanguage'] = sets[LANGUAGE_ACCOUNT_KEY]
        if all(key in sets for key in AI_ACCOUNT_SUFFIXES):
            sets['foundry'] = sorted(ip for key in AI_ACCOUNT_SUFFIXES for ip in sets.pop(key))
        else:
            del sets[LANGUAGE_ACCOUNT_KEY]
    bindings = {'subnets': prefixes, 'ips': ips, 'ipSets': sets, 'location': config['location']}
    sources = _rdp_sources(config, prefixes)
    if sources:
        bindings['cidrs'] = {'rdpSources': sources}
    return bindings


def _read_private_endpoint_sets(config, transport, nw, stem, pep_id, pep_prefix, targets, *, required,
                                permit_pending_bindings=False, archive_locations=None):
    archive_locations = archive_locations or {}
    sets = {}; seen_ips = set()
    for key, (suffix, target_id, group_ids, kind, api) in targets.items():
        is_ai_account = key in AI_ACCOUNT_SUFFIXES
        binding = 'foundry' if is_ai_account else 'auditFoundryBlob' if key in archive_locations else key
        if not (required('ipSets', binding)
                or key == LANGUAGE_ACCOUNT_KEY and required('ipSets', 'piiLanguage')
                or key == 'foundryCreative' and required('ipSets', 'piiCreative')):
            continue
        pe_id = nw + 'privateEndpoints/pep-' + stem + '-' + suffix
        pending_other = key in archive_locations or key in ('auditPlatformBlob', 'maintenanceBlob', 'certificateVault',
                                                             'certificateBlob', 'auditEventHub', 'piiReceipts')
        pe = _read(config, transport, pe_id, 'Microsoft.Network/privateEndpoints',
                   required=not (permit_pending_bindings and pending_other))
        if pe is None:
            # No missing binding is supplied to a rule or completion check.
            continue
        target = _read(config, transport, target_id, kind, api=api, state=False,
                        location=ai_account_location(config, key) if is_ai_account else archive_locations.get(key))
        if key == 'maintenanceBlob':
            props = target['properties']
            acl = props.get('networkAcls')
            if (target.get('kind') != 'StorageV2' or target['tags'].get('module') != 'maint'
                    or props.get('publicNetworkAccess') != 'Disabled' or props.get('allowSharedKeyAccess') is not False
                    or props.get('allowBlobPublicAccess') is not False or props.get('supportsHttpsTrafficOnly') is not True
                    or props.get('minimumTlsVersion') != 'TLS1_2' or not isinstance(acl, dict)
                    or acl.get('bypass') != 'None' or acl.get('defaultAction') != 'Deny'
                    or any(acl.get(field) not in (None, []) for field in ('ipRules', 'ipv6Rules', 'virtualNetworkRules'))
                    or not resource_rules_ok(config, MAINTENANCE, acl.get('resourceAccessRules'))):
                raise FixedNsgError('Maintenance Blob storage must require Private Link, HTTPS and Entra authentication')
        if key == DOCUMENT_ACCOUNT_KEY and (target.get('kind') != 'FormRecognizer'
                or target['properties'].get('publicNetworkAccess') != 'Disabled'
                or target['properties'].get('disableLocalAuth') is not True):
            raise FixedNsgError('Document Intelligence must be a dedicated account with Private Link and Entra authentication')
        if key == 'auditEventHub' and (target['properties'].get('publicNetworkAccess') != 'Disabled'
                                      or target['properties'].get('disableLocalAuth') is not True):
            raise FixedNsgError('The audit Event Hubs namespace must require Private Link and Entra authentication')
        if key == 'piiReceipts' and (target['properties'].get('publicNetworkAccess') != 'Disabled'
                                     or target['properties'].get('disableLocalAuth') is not True):
            raise FixedNsgError('The PII receipt account must require Private Link and Entra authentication')
        p = pe['properties']; connections = p.get('privateLinkServiceConnections')
        if (p.get('manualPrivateLinkServiceConnections', []) not in ([], None)
                or _ref(p.get('subnet')) != pep_id.casefold()
                or not isinstance(connections, list) or len(connections) != 1):
            raise FixedNsgError('The owned Private Endpoint configuration differs')
        connection = connections[0].get('properties', {})
        if (str(connection.get('privateLinkServiceId', '')).casefold() != target_id.casefold()
                or connection.get('groupIds') != group_ids
                or connection.get('privateLinkServiceConnectionState', {}).get('status') != 'Approved'):
            raise FixedNsgError('The owned Private Endpoint service connection is unverified')
        references = p.get('networkInterfaces'); addresses = []; seen_nics = set()
        if not isinstance(references, list) or not references: raise FixedNsgError('The owned endpoint NIC inventory is unavailable')
        nic_prefix = nw + 'networkInterfaces/'
        endpoint_name = pe_id.rsplit('/', 1)[-1]
        # Azure can truncate the endpoint name to 43 characters when assigning a NIC.
        generated_nic_prefix = f'(?:{re.escape(endpoint_name)}|{re.escape(endpoint_name[:43])})'
        generated_nic_name = re.compile(
            generated_nic_prefix + r'\.nic\.[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',
            re.IGNORECASE | re.ASCII,
        )
        for reference in references:
            identity = reference.get('id') if isinstance(reference, dict) else None
            if not isinstance(identity, str) or not identity.casefold().startswith(nic_prefix.casefold()):
                raise FixedNsgError('The owned endpoint NIC identity differs')
            nic_name = identity[len(nic_prefix):]
            if (identity.casefold() in seen_nics
                    or not (re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._()-]{0,79}', nic_name)
                            or generated_nic_name.fullmatch(nic_name))):
                raise FixedNsgError('The owned endpoint NIC identity differs')
            seen_nics.add(identity.casefold())
            nic = _read(config, transport, identity, 'Microsoft.Network/networkInterfaces', tags=False)
            if _ref(nic['properties'].get('privateEndpoint')) != pe_id.casefold(): raise FixedNsgError('The endpoint NIC backlink differs')
            entries = nic['properties'].get('ipConfigurations')
            if not isinstance(entries, list) or not entries: raise FixedNsgError('The endpoint NIC addresses are unavailable')
            for entry in entries:
                current = entry.get('properties', {})
                if _ref(current.get('subnet')) != pep_id.casefold(): raise FixedNsgError('The endpoint NIC subnet differs')
                address = _address(current.get('privateIPAddress'), pep_prefix)
                if address in seen_ips: raise FixedNsgError('The endpoint IP inventory is ambiguous')
                seen_ips.add(address); addresses.append(address)
        sets[key] = sorted(addresses)
    return sets


def _canonical_service_tag(value):
    tag, separator, region = value.partition('.')
    if separator and tag.casefold() in ('storage', 'sql'):
        return tag.capitalize() + '.' + region.casefold()
    return value


def _bind(tokens, bindings):
    result = []
    for token in tokens:
        kind, value = token.split(':', 1)
        if kind == 'subnet': result.append(bindings['subnets'][value])
        elif kind in ('ip', 'address'): result.append(bindings['ips'][value] + ('/32' if kind == 'ip' else ''))
        elif kind in ('ips', 'addresses'): result.extend(ip + ('/32' if kind == 'ips' else '') for ip in bindings['ipSets'][value])
        elif kind == 'cidrs': result.extend(bindings['cidrs'][value])
        elif kind in ('literal', 'tag'): result.append(value)
        elif kind == 'regional-tag': result.append(value + '.' + bindings['location'].casefold())
        else: raise FixedNsgError('The fixed manifest has an unsupported address token')
    return sorted(set(result))


def _definition(rule, bindings):
    try:
        return {'priority': rule['priority'], 'direction': rule['direction'], 'access': rule['access'], 'protocol': rule['protocol'],
                'sourcePortRange': [rule['sourcePort']], 'destinationPortRange': sorted(rule['destinationPorts']),
                'sourceAddressPrefix': _bind(rule['source'], bindings), 'destinationAddressPrefix': _bind(rule['destination'], bindings)}
    except (KeyError, TypeError, ValueError):
        raise FixedNsgError('The fixed manifest cannot bind to owned resource addresses') from None


def verify_fixed_nsg_inventory(parents, bindings, *, require_complete=False):
    """Accept only exact current rule tuples; completion also requires every rule."""
    subnets = bindings['subnets']
    fixed = _fixed_catalog(certificate='acme' in subnets, audit='relay' in subnets, pii='pii' in subnets,
                           firewall_ca='inspection' in subnets,
                           rdp=bool(bindings.get('cidrs', {}).get('rdpSources')), build='build' in subnets)
    for group, parent in parents.items():
        current = _inventory(parent)
        expected = fixed[group]['rules']
        for name, rule in current.items():
            if name not in expected or _properties(rule) != _definition(expected[name], bindings):
                raise FixedNsgError('An NSG has an unknown, manually modified or conflicting child rule')
        if require_complete and (parent is None or current.keys() != expected.keys()):
            raise FixedNsgError('The complete fixed NSG rule set has not been deployed and verified')


def _etag(value):
    tag = value.get('etag') if isinstance(value, dict) else None
    if (not isinstance(tag, str) or len(tag) > 512
            or not re.fullmatch(r'(?:W/)?"[^"\x00-\x20\x7f,]+"|[A-Za-z0-9._:-]+', tag)
            or tag in ('*', '"*"', 'W/"*"')):
        raise FixedNsgError('A concrete owned NSG child ETag is required')
    return tag


def verify_fixed_nsg_before_deployment(config, transport):
    """Use only resources already required by present rules when resuming infrastructure deployment."""
    parents = _parents(config, transport)
    groups, stem, prefixes = _scope(config)
    rdp_sources = _rdp_sources(config, prefixes)
    fixed = _fixed_catalog(certificate='acme' in prefixes, audit='relay' in prefixes, pii='pii' in prefixes,
                           firewall_ca='inspection' in prefixes, rdp=bool(rdp_sources), build='build' in prefixes)
    required_bindings = set()
    for group, parent in parents.items():
        for name in _inventory(parent):
            rule = fixed[group]['rules'].get(name)
            if rule is None:
                raise FixedNsgError('An NSG has an unknown, manually modified or conflicting child rule')
            for token in rule['source'] + rule['destination']:
                kind, value = token.split(':', 1)
                if kind in ('ip', 'address'):
                    required_bindings.add(('ips', value))
                elif kind in ('ips', 'addresses'):
                    required_bindings.add(('ipSets', value))

    if not required_bindings:
        if 'bastion' in prefixes:
            nw = groups['nw'] + '/providers/Microsoft.Network/'
            vnet = _read(config, transport, nw + 'virtualNetworks/vnet-' + stem,
                         'Microsoft.Network/virtualNetworks', required=False)
            subnets = vnet['properties'].get('subnets', []) if vnet else []
            _verify_bastion(config, transport, subnets, nw, stem, prefixes, required=False)
        verify_fixed_nsg_inventory(parents, {
            'subnets': prefixes, 'ips': {}, 'ipSets': {}, 'location': config['location'],
            'cidrs': {'rdpSources': rdp_sources},
        })
        return

    options = {'permit_unassociated_portal': True, 'permit_pending_bindings': True,
               '_required_bindings': frozenset(required_bindings)}
    bindings = read_fixed_nsg_bindings(config, transport, **options)
    verify_fixed_nsg_inventory(parents, bindings)
    if bindings != read_fixed_nsg_bindings(config, transport, **options):
        raise FixedNsgError('Resource addresses changed before infrastructure deployment')
    verify_fixed_nsg_inventory(_parents(config, transport), bindings)


def verify_fixed_nsg_after_deployment(config, transport):
    """Confirm the complete NSG catalog and its live bindings after infrastructure deployment."""
    parents = _parents(config, transport)
    bindings = read_fixed_nsg_bindings(config, transport)
    if 'acme' in config['network']['subnetPrefixes'] and 'acme' not in bindings['subnets']:
        raise FixedNsgError('The dedicated certificate subnet is missing after infrastructure deployment')
    verify_fixed_nsg_inventory(parents, bindings, require_complete=True)
    if bindings != read_fixed_nsg_bindings(config, transport):
        raise FixedNsgError('Resource addresses changed during NSG verification')
    verify_fixed_nsg_inventory(_parents(config, transport), bindings, require_complete=True)
