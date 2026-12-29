"""GatewayとPortalの用途別WAFを、配備と運用で共通して照合する。"""
from __future__ import annotations

import copy
import fnmatch
import json
from pathlib import Path
import re
import time

from deployment.helpers.paths import REPOSITORY
from validation.waf_contracts import (APP_GROUPS, APP_RULES, MODEL_WAF_PATHS, approved_group_scopes, contract_fields,
                           generated_manifest, model_operation_waf_path,
                           require_source_routes, render as check_contract_manifest)
from deployment.helpers.portal_gateway import (_etag, _ok, _writable, _writable_policy, gateway_id,
                                                NETWORK_API, portal_session_exclusions)
from deployment.helpers.waf_names import (DATA_POLICY_KEYS, GATEWAY_DATA_POLICY_KEYS,
                                           PORTAL_DATA_POLICY_KEYS,
                                           policy_id, require_gateway_path_owner)
from deployment.helpers.waf_body import (DISABLED_GATEWAY_PROFILES, ai_body_settings, portal_document_profile, raw_body_policy,
                                         ai_content_type_profile, ai_content_type_policy)
from deployment.helpers.waf_source_urls import source_url_exclusions


MANIFEST = REPOSITORY / 'apps/api-gateway/waf-data-exclusions.json'
PROTOCOL_POLICY_KEYS = {
    'gateway': ('g-base', 'g-auth', 'g-speech', 'g-document-upload'),
    'portal': ('p-base', 'p-auth'),
}
SCOPED_DATA_POLICY_KEYS = {'gateway': GATEWAY_DATA_POLICY_KEYS, 'portal': PORTAL_DATA_POLICY_KEYS}
RESERVED_POLICY_KEYS = frozenset(key for keys in PROTOCOL_POLICY_KEYS.values() for key in keys)

# These groups inspect application source syntax that is legitimate AI data.
# Protocol groups stay active; only the shared individual rule below is scoped
# to the same existing AI data fields. Parser, anomaly and CVE groups stay active.
AI_DATA_RULE_GROUPS = APP_GROUPS
# Only these existing signed control operations need an unbounded identifier.
# API publication and the exact operation contract must still match; this is not
# a general conversion of API templates into WAF wildcard paths.
SIGNED_OPERATION_ROUTES = (
    ('document-analysis-v1', 'tools/documents/v1', 'get_document_operation', 'GET',
     '/operations/{operationId}', 'documentAnalysisStatus', 'none', '/tools/documents/v1/operations/*'),
    ('openai-realtime-control-v1', 'models/openai-realtime/v1', 'realtime-hangup', 'POST',
     '/calls/{callId}/hangup', 'realtimeHangup', 'none', '/models/openai-realtime/v1/calls/*'),
)
OBSERVER_PATH = '/models/openai-realtime/v1/observer/'
CONTROL_DATA_SCOPES = {
    'g-document-status': {
        'scope': 'gateway', 'paths': frozenset({'/tools/documents/v1/operations/*'}),
        'headers': frozenset({'X-Core-Document-Ticket'}),
    },
    'g-realtime-ticket': {
        'scope': 'gateway', 'paths': frozenset({
            '/models/openai-realtime/v1/calls/*', '/models/openai-realtime/v1/observer/'}),
        'headers': frozenset({'X-Core-Call-Ticket'}),
    },
    'p-document-status': {
        'scope': 'portal', 'paths': frozenset({'/api/tools/documents/status'}),
        'values': frozenset({'handle'}),
    },
}
def _allows_ai_group(profile, item, approved=None):
    # Permission to use a whole group and the rendered exclusion come from the
    # same reviewed wire type. There is no second hand-maintained selector list.
    scope = (approved_group_scopes() if approved is None else approved).get(profile['name'])
    if (not scope or profile['scope'] != scope['scope'] or frozenset(profile['paths']) != scope['paths']
            or set(item) != {'matchVariable', 'selectorMatchOperator', 'selector', 'exclusionManagedRuleSets'}):
        return False
    return tuple(item[key] for key in ('matchVariable', 'selectorMatchOperator', 'selector')) in scope['fields']


def control_data_profile(profile):
    """Keep the original body limits on the finite handle/ticket control routes."""
    scope = CONTROL_DATA_SCOPES.get(profile.get('name'))
    paths = profile.get('paths')
    return bool(scope and profile.get('scope') == scope['scope'] and isinstance(paths, list)
                and paths and set(paths) <= scope['paths'])


def _approved_header(profile, item):
    scope = CONTROL_DATA_SCOPES.get(profile['name'])
    return bool(scope and profile['scope'] == scope['scope']
                and frozenset(profile['paths']) == scope['paths']
                and item.get('selectorMatchOperator') == 'Equals'
                and item.get('selector') in scope.get('headers', ()))


def exclusion(selector, group, rules, variable='RequestArgValues'):
    return {'matchVariable': variable, 'selectorMatchOperator': 'Equals', 'selector': selector,
            'exclusionManagedRuleSets': [{'ruleSetType': 'OWASP', 'ruleSetVersion': '3.2',
                'ruleGroups': [{'ruleGroupName': group, 'rules': [{'ruleId': rule} for rule in rules]}]}]}


def load_manifest(path=MANIFEST):
    if Path(path).resolve() == MANIFEST.resolve():
        check_contract_manifest(check=True)
    return _validate_manifest(json.loads(Path(path).read_text(encoding='utf-8')))


def _check_body_scope(profile, approved=None):
    """本文検査の停止を正本の経路だけに限定し、独自の引数除外も認めない。"""
    if profile['name'] not in DISABLED_GATEWAY_PROFILES:
        return
    scope = (approved_group_scopes() if approved is None else approved).get(profile['name'])
    if (not scope or profile['scope'] != 'gateway' or scope['scope'] != 'gateway'
            or not profile['paths'] or not set(profile['paths']) <= scope['paths'] or profile['exclusions']):
        raise ValueError('Uninspected WAF bodies require canonical Gateway paths without data exclusions')


def _validate_manifest(data):
    if not isinstance(data, dict) or data.get('version') != 2 or not isinstance(data.get('profiles'), list):
        raise ValueError('WAF manifest requires version 2 and profiles')
    names, paths = set(), set()
    approved = approved_group_scopes()
    for profile in data['profiles']:
        if (not isinstance(profile, dict) or not re.fullmatch(r'[gp]-[a-z][a-z0-9]*(?:-[a-z0-9]+)*', str(profile.get('name', '')))
                or len(profile['name']) > 42
                or profile.get('scope') not in ('gateway', 'portal') or profile['name'] in names
                or not profile['name'].startswith('g-' if profile['scope'] == 'gateway' else 'p-')
                or profile['name'] in RESERVED_POLICY_KEYS
                or profile['name'] not in DATA_POLICY_KEYS
                or not isinstance(profile.get('paths'), list) or not profile['paths']
                or not isinstance(profile.get('exclusions'), list)
                or (not profile['exclusions'] and profile['name'] not in DISABLED_GATEWAY_PROFILES)):
            raise ValueError('Invalid WAF manifest profile')
        names.add(profile['name'])
        for path_value in profile['paths']:
            key = (profile['scope'], str(path_value).casefold())
            control = CONTROL_DATA_SCOPES.get(profile['name'], {})
            signed_path = (isinstance(path_value, str) and profile['scope'] == control.get('scope')
                           and path_value in control.get('paths', ()))
            model_path = (profile['scope'] == 'gateway'
                          and path_value == MODEL_WAF_PATHS.get(profile['name']))
            if (not isinstance(path_value, str) or not (re.fullmatch(r'/[A-Za-z0-9_./-]+', path_value) or signed_path or model_path)
                    or any(part in ('', '.', '..') for part in path_value[1:].rstrip('/').split('/')) or key in paths):
                raise ValueError('WAF manifest paths must be unique exact or approved operation paths')
            paths.add(key)
        _check_body_scope(profile, approved)
        selectors = set()
        for item in profile['exclusions']:
            if (not isinstance(item, dict) or item.get('matchVariable') not in ('RequestArgValues', 'RequestArgKeys', 'RequestHeaderValues')
                    or (item.get('matchVariable') == 'RequestHeaderValues' and not _approved_header(profile, item))
                    or item.get('selectorMatchOperator') not in ('Equals', 'StartsWith')
                    or not isinstance(item.get('selector'), str) or not item['selector']
                    or item['selector'] == '*'
                    or (item.get('selectorMatchOperator') == 'StartsWith' and not item['selector'].endswith('.'))
                    or not isinstance(item.get('exclusionManagedRuleSets'), list)
                    or len(item['exclusionManagedRuleSets']) != 1):
                raise ValueError('WAF exclusions must select an explicit argument and scoped rules')
            selector_key = (item['matchVariable'], item['selectorMatchOperator'], item['selector'])
            if selector_key in selectors:
                raise ValueError('WAF exclusions require unique variable, operator and selector scopes')
            selectors.add(selector_key)
            rule_set = item['exclusionManagedRuleSets'][0]
            if (not isinstance(rule_set, dict)
                    or set(rule_set) != {'ruleSetType', 'ruleSetVersion', 'ruleGroups'}
                    or rule_set.get('ruleSetType') != 'OWASP' or rule_set.get('ruleSetVersion') != '3.2'
                    or not isinstance(rule_set.get('ruleGroups'), list) or not rule_set['ruleGroups']):
                raise ValueError('WAF manifest supports only rule-scoped OWASP 3.2 exclusions')
            groups = set()
            for group in rule_set['ruleGroups']:
                if not isinstance(group, dict) or set(group) not in ({'ruleGroupName'}, {'ruleGroupName', 'rules'}):
                    raise ValueError('Invalid WAF rule group shape')
                group_name = str(group.get('ruleGroupName', ''))
                if (group_name in groups or not
                        (re.fullmatch(r'REQUEST-9[0-9]{2}-[A-Z0-9-]+', group_name) or group_name == 'Known-CVEs')):
                    raise ValueError('Invalid WAF rule group')
                groups.add(group_name)
                if 'rules' not in group:
                    if (group_name not in AI_DATA_RULE_GROUPS
                            or not _allows_ai_group(profile, item, approved)):
                        raise ValueError('Whole WAF groups require an approved AI data field, exact route and manifest version 2')
                    continue
                rules = group.get('rules')
                if not isinstance(rules, list) or not rules or any(
                        not isinstance(rule, dict)
                        or set(rule) != {'ruleId'}
                        or not (re.fullmatch(r'9[0-9]{5}', str(rule.get('ruleId', ''))) or rule.get('ruleId') == '800100')
                        or rule['ruleId'] in ('949110', '980130')
                        or ((rule['ruleId'] == '800100') != (group_name == 'Known-CVEs')) for rule in rules):
                    raise ValueError('WAF exclusions require individual contributing rule IDs')
                if len({rule['ruleId'] for rule in rules}) != len(rules):
                    raise ValueError('WAF exclusion rule IDs must be unique within their group')
                for rule in rules:
                    if rule['ruleId'] == '921110' and (
                            rule['ruleId'] not in APP_RULES.get(group_name, ())
                            or not _allows_ai_group(profile, item, approved)):
                        raise ValueError('Common individual WAF rules require the existing approved AI data scope')
    return data


def _apis(config):
    if config.get('apiDefinitions') == []:
        if 'infrastructureApiDefinitions' in config:
            return config['infrastructureApiDefinitions']
        from catalog.standard_apis import infrastructure_api_definitions
        return infrastructure_api_definitions([])
    return config.get('apiDefinitions', [])


def _approved_observer(api, operation, constraint):
    """A same-URL custom API must not receive the signed-header exception."""
    return ((api.get('name'), api.get('path'), api.get('apiType'), operation.get('name'),
             operation.get('method'), operation.get('urlTemplate'), constraint.get('kind'),
             constraint.get('bodyFormat')) == (
                'openai-realtime-observer-v1', 'models/openai-realtime/v1/observer', 'websocket',
                'invoke', 'GET', '/', 'registeredOperation', 'none')
            and isinstance(api.get('websocket', {}).get('realtimeObserver'), dict))


def published_paths(config):
    """Publish exact routes and the approved signed/model operation patterns."""
    result = set()
    for api in _apis(config):
        mcp_path = api.get('mcp', {}).get('path')
        if isinstance(mcp_path, str) and re.fullmatch(r'[A-Za-z0-9_./-]+', mcp_path):
            result.add('/' + mcp_path.strip('/') + '/mcp')
        prefix = str(api.get('path', '')).strip('/')
        for operation in api.get('operations', []):
            path = '/' + prefix + str(operation.get('urlTemplate', ''))
            constraint = api.get('authorization', {}).get('operationConstraints', {}).get(operation.get('name'), {})
            model_path = model_operation_waf_path(api, operation, constraint)
            candidates = [path]
            if '{deployment}' in path:
                candidates = [path.replace('{deployment}', name) for name in constraint.get('allowedModels', [])
                              if isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_.-]+', name)]
            if model_path:
                result.add(model_path)
            else:
                result.update(value for value in candidates
                              if value != OBSERVER_PATH and re.fullmatch(r'/[A-Za-z0-9_./-]+', value))
            if _approved_observer(api, operation, constraint):
                result.add(OBSERVER_PATH)
            signature = (api.get('name'), api.get('path'), operation.get('name'), operation.get('method'),
                         operation.get('urlTemplate'), constraint.get('kind'), constraint.get('bodyFormat'))
            result.update(route[-1] for route in SIGNED_OPERATION_ROUTES if signature == route[:-1])
    return result


def selected_profiles(config, scopes=('gateway', 'portal'), manifest=None):
    data = load_manifest() if manifest is None else _validate_manifest(manifest)
    available = published_paths(config)
    # Canonical API operation signatures authorize tuning; model identifiers
    # do not restrict the two approved model route families.
    canonical = manifest is None or data == generated_manifest()
    model_patterns = set(MODEL_WAF_PATHS.values())
    needs_model_routes = any(profile['scope'] == 'gateway' and model_patterns.intersection(profile['paths'])
                             for profile in data['profiles'])
    uninspected = any(profile['name'] in DISABLED_GATEWAY_PROFILES for profile in data['profiles'])
    routes = require_source_routes(_apis(config)) if canonical or needs_model_routes or uninspected else None
    dynamic = {p['name']: p for p in routes['profiles']} if canonical else {}
    selected = []
    for profile in data['profiles']:
        if profile['scope'] not in scopes:
            continue
        declared_paths = profile['paths']
        if canonical and profile['scope'] == 'gateway':
            declared_paths = dynamic.get(profile['name'], {}).get('paths', [])
        paths = [path for path in declared_paths if profile['scope'] == 'portal' or path in available]
        if paths:
            selected.append({**copy.deepcopy(profile), 'paths': paths})
    return selected


def plan(config, scopes=('gateway', 'portal'), manifest=None):
    profiles = selected_profiles(config, scopes, manifest)
    external = bool(config.get('gateway', {}).get('existingWafPolicyId'))
    return {'status': 'external-policy-skipped' if external else 'planned', 'azureWrites': 0,
            'profiles': [{'name': item['name'], 'scope': item['scope'], 'paths': item['paths'],
                          'requestBodyCheck': item['name'] not in DISABLED_GATEWAY_PROFILES,
                          'exclusions': _unique(item['exclusions'] + source_url_exclusions(item))}
                         for item in profiles]}


def _unique(items):
    result = []
    for item in items:
        if item not in result:
            result.append(copy.deepcopy(item))
    return result


def _path_pattern(value):
    """Interpret only literal paths and one terminal AppGW wildcard."""
    if (not isinstance(value, str) or not value.startswith('/')
            or any(character in value for character in ('?', '#', '\\', '\x00'))
            or value.count('*') > 1 or '*' in value and not value.endswith('*')):
        raise ValueError('Model WAF routing has an unsupported existing path pattern')
    return value[:-1].casefold() if value.endswith('*') else value.casefold(), value.endswith('*')


def path_patterns_overlap(left, right):
    """Compare AppGW exact/terminal patterns without case-sensitive matching."""
    left_path, left_wildcard = _path_pattern(left)
    right_path, right_wildcard = _path_pattern(right)
    if left_wildcard and right_wildcard:
        return left_path.startswith(right_path) or right_path.startswith(left_path)
    if left_wildcard:
        return right_path.startswith(left_path)
    if right_wildcard:
        return left_path.startswith(right_path)
    return left_path == right_path


def _path_pattern_covers(pattern, path):
    parent, wildcard = _path_pattern(pattern)
    child, child_wildcard = _path_pattern(path)
    return child.startswith(parent) if wildcard else not child_wildcard and child == parent


def _flux_previous_paths(mapping, profile, identifier, pool, backend):
    """同一の画像専用規則で、生成・編集の旧2経路だけを新経路に置き換える。"""
    prefix = '/models/blackforestlabs/v1/flux-2'
    shared = {prefix + '/' + action for action in ('generations', 'edits')}
    rules = mapping.get('pathRules', [])
    owned = [rule for rule in rules if rule.get('name') == 'waf-data-g-images']
    if not any(shared.intersection(rule['properties'].get('paths', [])) for rule in rules):
        return None
    if len(owned) != 1:
        raise ValueError('The shared FLUX paths require one owned image rule')
    current = owned[0]['properties']
    if (str(current.get('firewallPolicy', {}).get('id', '')).casefold() != identifier.casefold()
            or current.get('backendAddressPool') != pool or current.get('backendHttpSettings') != backend
            or current.get('rewriteRuleSet') != mapping.get('defaultRewriteRuleSet')):
        raise ValueError('The shared FLUX route owner, backend or rewrite differs')
    # 公開中の各転送先に生成・編集の両方があり、他の画像経路は変更しない。
    paths = set(profile['paths'])
    separate = {path for path in paths if path.startswith(prefix + '-')}
    pairs = [{f'{prefix}-{variant}/{action}' for action in ('generations', 'edits')}
             for variant in ('flex', 'pro')]
    previous = (paths - separate) | shared
    if (not separate or separate != set().union(*(pair for pair in pairs if pair <= paths))
            or sorted(current['paths']) != sorted(previous)):
        raise ValueError('The FLUX change must replace exactly the complete shared image paths')
    for rule in rules:
        if rule is not owned[0] and any(path_patterns_overlap(path, target)
                                       for path in rule['properties'].get('paths', [])
                                       for target in shared | separate):
            raise ValueError('Another rule overlaps the FLUX path migration')
    return previous


def _check_model_route_overlaps(mapping, profile, identifier, base_id, pool, backend):
    """Keep the approved model family from taking over independent routes."""
    pattern = MODEL_WAF_PATHS.get(profile['name'])
    if profile['scope'] != 'gateway' or pattern not in profile['paths']:
        return
    for rule in mapping.get('pathRules', []):
        current = rule['properties']
        paths = current.get('paths', [])
        if not isinstance(paths, list) or not paths:
            raise ValueError('Model WAF routing has an unsupported existing path pattern')
        # The same owned route may replace its finite model paths. Any old
        # paths outside the approved new scope must be reviewed before removal.
        if rule.get('name') == 'waf-data-' + profile['name']:
            if str(current.get('firewallPolicy', {}).get('id', '')).casefold() != identifier.casefold():
                raise ValueError('Data WAF path rule name has another owner')
            if current.get('backendAddressPool') != pool or current.get('backendHttpSettings') != backend:
                raise ValueError('Data WAF owned path has another backend')
            if current.get('rewriteRuleSet') != mapping.get('defaultRewriteRuleSet'):
                raise ValueError('Data WAF owned path has a distinct rewrite')
            if not all(any(_path_pattern_covers(wanted, path) for wanted in profile['paths']) for path in paths):
                raise ValueError('Model WAF owned path rule has an unapproved scope')
            continue
        for path in paths:
            if not path_patterns_overlap(path, pattern):
                continue
            # A parent route using the same default protection, forwarding and
            # rewrite is the existing fallback. Keep it for the other paths.
            default_parent = (_path_pattern(path)[1] and path.casefold() != pattern.casefold()
                and _path_pattern_covers(path, pattern)
                and str(current.get('firewallPolicy', {}).get('id', base_id)).casefold() == base_id.casefold()
                and current.get('backendAddressPool') == pool and current.get('backendHttpSettings') == backend
                and current.get('rewriteRuleSet') == mapping.get('defaultRewriteRuleSet'))
            if not default_parent:
                raise ValueError('Model WAF prefix overlaps an independent path rule')


def canonical_gateway(body):
    """Ignore ARM identity metadata and three validated GET backlink arrays.

    Reference objects such as firewallPolicy/backendAddressPool keep their IDs,
    so comparisons still detect changed policies, backends and rewrite bindings.
    The PUT body is unchanged; this normalization is only for comparison.
    """
    result = _writable(body)
    properties = result.get('properties', {})
    roots = set()
    def root_from(identifier, suffix=''):
        if not isinstance(identifier, str) or not identifier.casefold().endswith(suffix.casefold()):
            return
        candidate = identifier[:-len(suffix)] if suffix else identifier
        if re.fullmatch(r'/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft.Network/applicationGateways/[^/]+', candidate, re.I):
            roots.add(candidate.casefold())
    root_from(body.get('id'))
    collections = ('backendAddressPools', 'backendHttpSettingsCollection', 'rewriteRuleSets')
    for collection in (*collections, 'urlPathMaps'):
        items = properties.get(collection, [])
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and isinstance(item.get('name'), str):
                root_from(item.get('id'), '/' + collection + '/' + item['name'])
    maps = properties.get('urlPathMaps', [])
    maps = maps if isinstance(maps, list) else []
    map_names = {item['name'] for item in maps if isinstance(item, dict) and isinstance(item.get('name'), str)}
    # PUT bodies omit the root id; a route's owned map reference can identify it.
    routes = properties.get('requestRoutingRules', [])
    for route in routes if isinstance(routes, list) else []:
        reference = route.get('properties', {}).get('urlPathMap', {}) if isinstance(route, dict) else {}
        if isinstance(reference, dict):
            for name in map_names:
                root_from(reference.get('id'), '/urlPathMaps/' + name)
    owned_rules = set()
    if len(roots) == 1:
        root = next(iter(roots))
        for mapping in maps:
            if not isinstance(mapping, dict) or not isinstance(mapping.get('name'), str):
                continue
            rules = mapping.get('properties', {}).get('pathRules', [])
            for rule in rules if isinstance(rules, list) else []:
                if (isinstance(rule, dict) and isinstance(rule.get('name'), str)
                        and isinstance(rule.get('properties'), dict)):
                    owned_rules.add((root + '/urlPathMaps/' + mapping['name'] + '/pathRules/' + rule['name']).casefold())
    # Azure derives these reverse references from urlPathMaps.pathRules. Never
    # normalize the actual path rules or similarly named fields in other places.
    for collection in collections:
        items = properties.get(collection, [])
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get('name'), str):
                continue
            props = item.get('properties')
            links = props.get('pathRules') if isinstance(props, dict) else None
            if len(roots) == 1 and isinstance(links, list) and all(
                    isinstance(link, dict) and set(link) == {'id'}
                    and isinstance(link['id'], str) and link['id'].casefold() in owned_rules for link in links):
                props.pop('pathRules')
    def clean(value):
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            named_resource = isinstance(value.get('name'), str) and isinstance(value.get('properties'), dict)
            return {key: clean(item) for key, item in value.items()
                    if not (named_resource and key in ('id', 'type'))}
        return value
    return clean(result)


def _known_exclusion(item):
    if (not isinstance(item, dict) or set(item) != {
            'matchVariable', 'selectorMatchOperator', 'selector', 'exclusionManagedRuleSets'}
            or not all(isinstance(item.get(key), str)
                       for key in ('matchVariable', 'selectorMatchOperator', 'selector'))):
        return False
    rule_sets = item['exclusionManagedRuleSets']
    if not isinstance(rule_sets, list) or len(rule_sets) != 1:
        return False
    rule_set = rule_sets[0]
    if (not isinstance(rule_set, dict) or set(rule_set) != {'ruleSetType', 'ruleSetVersion', 'ruleGroups'}
            or (rule_set['ruleSetType'], rule_set['ruleSetVersion']) != ('OWASP', '3.2')
            or not isinstance(rule_set['ruleGroups'], list) or not rule_set['ruleGroups']):
        return False
    return all(isinstance(group, dict) and set(group) in ({'ruleGroupName'}, {'ruleGroupName', 'rules'})
               and isinstance(group['ruleGroupName'], str)
               and ('rules' not in group or isinstance(group['rules'], list)
                    and all(isinstance(rule, dict) and set(rule) == {'ruleId'}
                            and isinstance(rule['ruleId'], str) for rule in group['rules']))
               for group in rule_set['ruleGroups'])


def canonical_policy(body):
    """Compare Azure's empty whole-group rule lists with omitted rule lists.

    This is comparison-only: manifest validation and the PUT body retain their
    explicit forms. Exclusions have set membership semantics, so compare the
    order of fully recognized exclusions independently while preserving every
    value, duplicate, key and nested override. Unknown shapes stay conservative.
    """
    result = _writable_policy(body)
    exclusions = result.get('properties', {}).get('managedRules', {}).get('exclusions', [])
    if isinstance(exclusions, list):
        for item in exclusions:
            rule_sets = item.get('exclusionManagedRuleSets', []) if isinstance(item, dict) else []
            if not isinstance(rule_sets, list):
                continue
            for rule_set in rule_sets:
                if (not isinstance(rule_set, dict)
                        or (rule_set.get('ruleSetType'), rule_set.get('ruleSetVersion')) != ('OWASP', '3.2')):
                    continue
                groups = rule_set.get('ruleGroups', [])
                if not isinstance(groups, list):
                    continue
                for group in groups:
                    if (isinstance(group, dict) and set(group) == {'ruleGroupName', 'rules'}
                            and isinstance(group['ruleGroupName'], str)
                            and group['ruleGroupName'] in AI_DATA_RULE_GROUPS
                            and isinstance(group['rules'], list) and not group['rules']):
                        group.pop('rules')
        if all(_known_exclusion(item) for item in exclusions):
            exclusions.sort(key=lambda item: json.dumps(item, sort_keys=True, separators=(',', ':')))
    return result


def data_scope_exclusions(profile):
    """Only the common Portal cookie is implicit; data exceptions are explicit."""
    return portal_session_exclusions() if profile['scope'] == 'portal' else []


def exclusion_is_covered(existing, desired):
    """Accept an existing scope only when every old rule remains excluded.

    A whole group covers its individual IDs. A delimited JSON data prefix also
    covers exact descendants or narrower prefixes of the same variable. A
    sibling field, another variable, an omitted rule set or an unknown object
    shape is not silently treated as equivalent.
    """
    if existing == desired:
        return True
    scope_keys = ('matchVariable', 'selectorMatchOperator', 'selector')
    expected_keys = set(scope_keys) | {'exclusionManagedRuleSets'}
    if (not isinstance(existing, dict) or not isinstance(desired, dict)
            or set(existing) != expected_keys or set(desired) != expected_keys
            or existing['matchVariable'] != desired['matchVariable']):
        return False
    old_operator, new_operator = existing['selectorMatchOperator'], desired['selectorMatchOperator']
    old_selector, new_selector = existing['selector'], desired['selector']
    if not isinstance(old_selector, str) or not isinstance(new_selector, str):
        return False
    if new_operator == 'Equals':
        if old_operator != 'Equals' or old_selector != new_selector:
            return False
    elif new_operator == 'StartsWith':
        if (old_operator not in ('Equals', 'StartsWith') or not new_selector.endswith('.')
                or not old_selector.startswith(new_selector)):
            return False
    else:
        return False
    old_sets, new_sets = existing['exclusionManagedRuleSets'], desired['exclusionManagedRuleSets']
    if not isinstance(old_sets, list) or not old_sets or not isinstance(new_sets, list):
        return False
    for old in old_sets:
        if (not isinstance(old, dict) or set(old) != {'ruleSetType', 'ruleSetVersion', 'ruleGroups'}
                or not isinstance(old['ruleGroups'], list) or not old['ruleGroups']):
            return False
        matches = [new for new in new_sets if isinstance(new, dict)
                   and (new.get('ruleSetType'), new.get('ruleSetVersion')) ==
                   (old['ruleSetType'], old['ruleSetVersion'])]
        if len(matches) != 1 or not isinstance(matches[0].get('ruleGroups'), list):
            return False
        for old_group in old['ruleGroups']:
            if (not isinstance(old_group, dict)
                    or set(old_group) not in ({'ruleGroupName'}, {'ruleGroupName', 'rules'})):
                return False
            groups = [new for new in matches[0]['ruleGroups'] if isinstance(new, dict)
                      and new.get('ruleGroupName') == old_group['ruleGroupName']]
            if len(groups) != 1:
                return False
            new_group = groups[0]
            if set(new_group) == {'ruleGroupName'}:
                continue
            old_rules, new_rules = old_group.get('rules'), new_group.get('rules')
            if (set(new_group) != {'ruleGroupName', 'rules'} or not old_rules
                    or not isinstance(old_rules, list) or not isinstance(new_rules, list)
                    or any(not isinstance(rule, dict) or set(rule) != {'ruleId'}
                           for rule in old_rules + new_rules)):
                return False
            if not {rule['ruleId'] for rule in old_rules} <= {rule['ruleId'] for rule in new_rules}:
                return False
    return True


def _owned_argument_exclusion(item, fields):
    """本文検査を停止する経路の、入力契約で定義した引数除外だけを解消する。"""
    if not _known_exclusion(item) or item['matchVariable'] not in ('RequestArgValues', 'RequestArgKeys'):
        return False
    field = fields.get((item['matchVariable'], item['selectorMatchOperator'], item['selector']))
    if not field:
        return False
    seen = set()
    for group in item['exclusionManagedRuleSets'][0]['ruleGroups']:
        name, rules = group['ruleGroupName'], group.get('rules', [])
        if name in seen:
            return False
        seen.add(name)
        if not rules:
            if name not in field['groups']:
                return False
            continue
        if name not in APP_GROUPS and name not in ('REQUEST-920-PROTOCOL-ENFORCEMENT',
                                                     'REQUEST-921-PROTOCOL-ATTACK', 'Known-CVEs'):
            return False
        pattern = '800100' if name == 'Known-CVEs' else name.split('-')[1] + '[0-9]{3}'
        ids = {rule['ruleId'] for rule in rules}
        if len(ids) != len(rules) or any(not re.fullmatch(pattern, rule_id) for rule_id in ids):
            return False
    return True


def _other_policy_settings(value):
    """個別に照合する設定・引数除外以外の変更も、専用ポリシーの更新前に検出する。"""
    result = copy.deepcopy(value)
    properties = result['properties']
    properties.pop('policySettings', None)
    properties.pop('customRules', None)
    properties.get('managedRules', {}).pop('exclusions', None)
    return result


def desired_policy(base, profile, config, sources=()):
    _check_body_scope(profile)
    baseline = _writable_policy(base)
    if portal_document_profile(profile):
        desired = raw_body_policy(base)
    elif ai_content_type_profile(profile):
        desired = ai_content_type_policy(base, profile)
    else:
        desired = copy.deepcopy(baseline)
    properties = desired['properties']
    settings = baseline['properties'].get('policySettings', {})
    if (settings.get('state') != 'Enabled' or settings.get('mode') != 'Prevention'
            or settings.get('requestBodyCheck') is not True):
        raise ValueError('Data WAF requires enabled Prevention mode with request body inspection')
    properties['policySettings'] = (copy.deepcopy(settings) if control_data_profile(profile)
                                    else ai_body_settings(settings, profile['name']))
    managed = properties.get('managedRules', {})
    sets = managed.get('managedRuleSets', [])
    if len([item for item in sets if item.get('ruleSetType') == 'OWASP' and item.get('ruleSetVersion') == '3.2']) != 1:
        raise ValueError('Data WAF requires the existing OWASP 3.2 rule set')
    # 制御項目の型分類は維持し、入力文書URLの承認済み個別規則だけを別正本から合成します。
    known = _unique(managed.get('exclusions', []) + data_scope_exclusions(profile)
                    + profile['exclusions'] + source_url_exclusions(profile))
    if len(known) > 200:
        raise ValueError('Composed WAF policy exceeds the 200 exclusion limit')
    fields = {}
    if sources and profile['name'] in DISABLED_GATEWAY_PROFILES:
        fields = {(f['matchVariable'], f['selectorMatchOperator'], f['selector']): f
                  for f in contract_fields(profile['name'])}
    for source in sources:
        observed = _writable_policy(source)
        current = observed['properties']
        own_profile = bool(fields) and str(source.get('id', '')).casefold() == policy_id(config, profile['name']).casefold()
        allowed_settings = [settings, properties['policySettings']]
        if own_profile:
            allowed_settings.append(ai_body_settings(settings))
            if _other_policy_settings(observed) not in (_other_policy_settings(baseline), _other_policy_settings(desired)):
                raise ValueError('Existing path WAF protection differs; review the dedicated policy before updating')
        if (current.get('policySettings') not in allowed_settings
                or current.get('customRules', []) not in (baseline['properties'].get('customRules', []), properties.get('customRules', []))):
            raise ValueError('Existing path WAF protection differs; reconcile its settings explicitly before combining paths')
        for item in current.get('managedRules', {}).get('exclusions', []):
            if own_profile and current['policySettings']['requestBodyCheck'] and _owned_argument_exclusion(item, fields):
                continue
            if not any(exclusion_is_covered(item, candidate) for candidate in known):
                raise ValueError('Represent the existing path-specific WAF exclusion in the manifest before consolidation')
        for rule_set in current.get('managedRules', {}).get('managedRuleSets', []):
            matches = [item for item in sets if (item.get('ruleSetType'), item.get('ruleSetVersion')) ==
                       (rule_set.get('ruleSetType'), rule_set.get('ruleSetVersion'))]
            if len(matches) != 1:
                raise ValueError('Existing path WAF uses another rule set')
            original = [item for item in baseline['properties'].get('managedRules', {}).get('managedRuleSets', [])
                        if (item.get('ruleSetType'), item.get('ruleSetVersion')) ==
                           (rule_set.get('ruleSetType'), rule_set.get('ruleSetVersion'))]
            if rule_set.get('ruleGroupOverrides', []) not in (matches[0].get('ruleGroupOverrides', []),
                    original[0].get('ruleGroupOverrides', []) if len(original) == 1 else None):
                raise ValueError('Existing path WAF overrides differ; preserve them in a separate protocol policy')
    managed['exclusions'] = known
    return desired


def _scope_mapping(body, expected, scope):
    properties = body['properties']
    listener_name, route_name, map_name, pool_name, backend_name = (
        ('listener-https', 'rule-https-to-apim', 'pathmap-protocols', 'bepool-apim', 'behttp-apim') if scope == 'gateway'
        else ('portal-https', 'rule-portal-https', 'pathmap-portal-auth', 'bepool-portal', 'behttp-portal'))
    def one(items, name):
        selected = [item for item in items if item.get('name') == name]
        if len(selected) != 1:
            raise ValueError('Data WAF requires the owned listener, route and backend')
        return selected[0]['properties']
    listener = one(properties.get('httpListeners', []), listener_name)
    if listener.get('protocol') != 'Https':
        raise ValueError('Data WAF requires the HTTPS listener')
    route = one(properties.get('requestRoutingRules', []), route_name)
    if str(route.get('httpListener', {}).get('id', '')).casefold() != (expected + '/httpListeners/' + listener_name).casefold():
        raise ValueError('Data WAF routing rule uses another listener')
    pool, backend = {'id': expected + '/backendAddressPools/' + pool_name}, {'id': expected + '/backendHttpSettingsCollection/' + backend_name}
    maps = properties.setdefault('urlPathMaps', [])
    if route.get('ruleType') == 'Basic':
        if route.get('backendAddressPool') != pool or route.get('backendHttpSettings') != backend:
            raise ValueError('Data WAF basic route uses another backend')
        mapping = {'defaultBackendAddressPool': pool, 'defaultBackendHttpSettings': backend, 'pathRules': []}
        if route.get('rewriteRuleSet'):
            mapping['defaultRewriteRuleSet'] = route['rewriteRuleSet']
        if any(item.get('name') == map_name for item in maps):
            raise ValueError('Data WAF path map already exists on a basic route')
        maps.append({'name': map_name, 'properties': mapping})
        route.update(ruleType='PathBasedRouting', urlPathMap={'id': expected + '/urlPathMaps/' + map_name})
        for key in ('backendAddressPool', 'backendHttpSettings', 'rewriteRuleSet'):
            route.pop(key, None)
    else:
        if (route.get('ruleType') != 'PathBasedRouting' or str(route.get('urlPathMap', {}).get('id', '')).casefold() !=
                (expected + '/urlPathMaps/' + map_name).casefold()):
            raise ValueError('Data WAF route uses another path map')
        mapping = one(maps, map_name)
        if mapping.get('defaultBackendAddressPool') != pool or mapping.get('defaultBackendHttpSettings') != backend:
            raise ValueError('Data WAF path map uses another default backend')
    return mapping, pool, backend


def reconcile(config, transport, *, scopes=('gateway', 'portal'), manifest=None, execute=True,
              timeout=1200, sleep=time.sleep, monotonic=time.monotonic, progress=print):
    data = load_manifest() if manifest is None else _validate_manifest(manifest)
    profiles = selected_profiles(config, scopes, manifest)
    receipt = plan(config, scopes, manifest)
    if not execute or receipt['status'] == 'external-policy-skipped' or not profiles:
        return receipt
    expected = gateway_id(config)
    target = expected + '?api-version=' + NETWORK_API
    response = transport.request('GET', target)
    source = _ok(response, 'read data WAF routing')
    if str(source.get('id', '')).casefold() != expected.casefold() or source.get('properties', {}).get('provisioningState') != 'Succeeded':
        raise ValueError('Selected Application Gateway is not ready')
    if source['properties'].get('sku', {}).get('name') == 'Standard_v2':
        return {**receipt, 'status': 'waf-not-enabled-skipped'}
    if source['properties'].get('sku', {}).get('name') != 'WAF_v2':
        raise ValueError('Data WAF requires WAF_v2')
    base_id = policy_id(config, 'g-base')
    if str(source['properties'].get('firewallPolicy', {}).get('id', '')).casefold() != base_id.casefold():
        return {**receipt, 'status': 'external-policy-skipped'}
    update, cache, changes = _writable(source), {}, []
    def read_policy(identifier, optional=False):
        if identifier not in cache:
            observed = transport.request('GET', identifier + '?api-version=' + NETWORK_API)
            if optional and observed.get('statusCode') == 404:
                return observed, None
            value = _ok(observed, 'read data WAF policy')
            if str(value.get('id', '')).casefold() != identifier.casefold():
                raise ValueError('WAF response identifies another policy')
            cache[identifier] = (observed, value)
        return cache[identifier]
    _, base = read_policy(base_id)
    # Inspect the original route map before any profile can remove or reorder
    # paths in the candidate update. All Azure PUTs remain after validation.
    model_routing_snapshot = _writable(source)
    previous_paths = {}
    for profile in profiles:
        if profile['scope'] != 'gateway' or profile['name'] not in MODEL_WAF_PATHS:
            continue
        mapping, pool, backend = _scope_mapping(model_routing_snapshot, expected, profile['scope'])
        identifier = policy_id(config, profile['name'])
        if profile['name'] == 'g-images':
            prior = _flux_previous_paths(mapping, profile, identifier, pool, backend)
            if prior is not None:
                previous_paths[identifier] = prior
                profile = {**profile, 'paths': prior}
        _check_model_route_overlaps(mapping, profile, identifier, base_id, pool, backend)
    for profile in profiles:
        identifier = policy_id(config, profile['name'])
        owned_keys = ['g-base', *PROTOCOL_POLICY_KEYS[profile['scope']],
                      *SCOPED_DATA_POLICY_KEYS[profile['scope']]]
        owned_ids = {policy_id(config, key).casefold() for key in owned_keys}
        mapping, pool, backend = _scope_mapping(update, expected, profile['scope'])
        listener_name = 'listener-https' if profile['scope'] == 'gateway' else 'portal-https'
        listener = next(item['properties'] for item in update['properties']['httpListeners'] if item['name'] == listener_name)
        configured_host = config.get('gateway' if profile['scope'] == 'gateway' else 'portal', {}).get('publicHostName')
        if configured_host and listener.get('hostName') != configured_host:
            raise ValueError('Data WAF listener has another public host')
        listener_policy = listener.get('firewallPolicy', {}).get('id')
        allowed_listener_policies = {base_id.casefold()}
        if profile['scope'] == 'portal':
            allowed_listener_policies.add(policy_id(config, 'p-base').casefold())
        if listener_policy and listener_policy.casefold() not in allowed_listener_policies:
            raise ValueError('Data WAF listener uses another policy')
        sources, kept, existing_slot = [], [], None
        rule_paths = profile['paths']
        wanted = {path.casefold() for path in profile['paths']}
        for rule in mapping.setdefault('pathRules', []):
            current = rule['properties']
            if rule.get('name') == 'waf-data-' + profile['name']:
                if str(current.get('firewallPolicy', {}).get('id', '')).casefold() != identifier.casefold():
                    raise ValueError('Data WAF path rule name has another owner')
                if current.get('backendAddressPool') != pool or current.get('backendHttpSettings') != backend:
                    raise ValueError('Data WAF owned path has another backend')
                if current.get('rewriteRuleSet') and current['rewriteRuleSet'] != mapping.get('defaultRewriteRuleSet'):
                    raise ValueError('Data WAF owned path has a distinct rewrite')
                existing_slot = len(kept)
                # 同一ルール内のパス順をARMが変更しても、経路を再配備しない。
                if sorted(current.get('paths', [])) == sorted(rule_paths):
                    rule_paths = current['paths']
                continue
            overlap = [path for path in current.get('paths', []) if path.casefold() in wanted]
            if overlap:
                if current.get('backendAddressPool') != pool or current.get('backendHttpSettings') != backend:
                    raise ValueError('Data WAF exact path uses another backend')
                if current.get('rewriteRuleSet') and current['rewriteRuleSet'] != mapping.get('defaultRewriteRuleSet'):
                    raise ValueError('Data WAF exact path has a distinct rewrite; preserve it in a separate profile')
                current_id = current.get('firewallPolicy', {}).get('id', base_id)
                if current_id.casefold() != identifier.casefold():
                    if current_id.casefold() not in owned_ids:
                        raise ValueError('Data WAF exact path uses an external policy')
                    sources.append(read_policy(current_id)[1])
                remaining = [path for path in current['paths'] if path.casefold() not in wanted]
                if remaining:
                    kept.append({**rule, 'properties': {**current, 'paths': remaining}})
            else:
                kept.append(rule)
        observed, existing = read_policy(identifier, optional=True)
        if profile['name'] in DISABLED_GATEWAY_PROFILES:
            if identifier in previous_paths and existing is None:
                raise ValueError('The image policy must already exist to migrate FLUX paths')
            require_gateway_path_owner(source, identifier, previous_paths.get(identifier, profile['paths']), existing)
        desired = desired_policy(base, profile, config, sources + ([existing] if existing else []))
        # Idempotent data policies are generated from the manifest, never accumulated from themselves.
        if existing is None or canonical_policy(existing) != canonical_policy(desired):
            changes.append((identifier, desired, {'If-Match': _etag(observed)} if existing else {'If-None-Match': '*'}))
        props = {'paths': rule_paths, 'firewallPolicy': {'id': identifier},
                 'backendAddressPool': pool, 'backendHttpSettings': backend}
        if mapping.get('defaultRewriteRuleSet'):
            props['rewriteRuleSet'] = copy.deepcopy(mapping['defaultRewriteRuleSet'])
        # Keep independent rules in place, but never leave an owned exact path
        # behind a wildcard that would intercept it. App Gateway paths ignore case.
        position = existing_slot if existing_slot is not None else 0
        for index, rule in enumerate(kept[:position]):
            if any('*' in pattern and any(fnmatch.fnmatchcase(path.casefold(), pattern.casefold())
                                         for path in profile['paths'])
                   for pattern in rule['properties'].get('paths', [])):
                position = index
                break
        kept.insert(position,
                    {'name': 'waf-data-' + profile['name'], 'properties': props})
        mapping['pathRules'] = kept
    deadline = monotonic() + timeout
    def apply(identifier, desired, headers, policy):
        path = identifier + '?api-version=' + NETWORK_API
        _ok(transport.request('PUT', path, desired, headers=headers), 'update data WAF', (200, 201, 202), require_body=False)
        expected_state = canonical_policy(desired) if policy else canonical_gateway(desired)
        notice = monotonic() + 45
        while monotonic() < deadline:
            value = _ok(transport.request('GET', path), 'read data WAF update')
            state = value.get('properties', {}).get('provisioningState')
            if state == 'Succeeded' and (canonical_policy(value) if policy else canonical_gateway(value)) == expected_state:
                return
            if state in ('Failed', 'Canceled', 'Deleting'):
                raise ValueError('Data WAF update failed')
            if monotonic() >= notice:
                progress('WAF: パス別ポリシーの反映を待っています。', flush=True)
                notice = monotonic() + 45
            sleep(10)
        # 期限直後の収束は同じ完全一致条件で一度だけ確認し、PUTは再送しません。
        value = _ok(transport.request('GET', path), 'read data WAF final update')
        state = value.get('properties', {}).get('provisioningState')
        matched = (canonical_policy(value) if policy else canonical_gateway(value)) == expected_state
        if state == 'Succeeded' and matched:
            return
        state_label = state if state in ('Succeeded', 'Updating', 'Creating', 'Failed', 'Canceled', 'Deleting') else 'Unknown'
        mismatch = 'false' if matched else 'true'
        outcome = 'failed' if state in ('Failed', 'Canceled', 'Deleting') else 'pending'
        raise ValueError(f'Data WAF update is {outcome}; provisioningState={state_label}; configurationMismatch={mismatch}')
    gateway_changed = canonical_gateway(update) != canonical_gateway(source)
    # Reject an unverifiable initial read before changing any owned policy.
    if gateway_changed:
        _etag(response)
    for identifier, desired, headers in changes:
        apply(identifier, desired, headers, True)
    if gateway_changed:
        # Updating an associated WAF policy can advance the Gateway ETag without
        # changing its configuration. Rebind only after a complete drift check;
        # an external configuration change must never be overwritten.
        fresh_response = transport.request('GET', target)
        fresh = _ok(fresh_response, 'reread data WAF routing')
        if (str(fresh.get('id', '')).casefold() != expected.casefold()
                or fresh.get('properties', {}).get('provisioningState') != 'Succeeded'
                or canonical_gateway(fresh) != canonical_gateway(source)):
            raise ValueError('Application Gateway changed before WAF routing update; inspect current state before retrying')
        apply(expected, update, {'If-Match': _etag(fresh_response)}, False)
    return {**receipt, 'status': 'reconciled', 'azureWrites': len(changes) + int(gateway_changed),
            'policyUpdates': len(changes), 'gatewayUpdated': gateway_changed}
