#!/usr/bin/env python3
"""Render reviewed wire types into the static Bicep WAF data manifest.

The catalog classifies input *types*, independently of model identifiers. Arrays
use the index-free dotted names emitted by Application Gateway CRS 3.2. Provider
acceptance and HTTP/WSS application validation are deliberately separate tests.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse
import copy
import json
import re
from catalog.model_capabilities import apply_model_capabilities, load_model_capabilities

ROOT = Path(__file__).resolve().parents[2]
CATALOG = 'apps/api-gateway/waf-input-contracts.json'
MANIFEST = 'apps/api-gateway/waf-data-exclusions.json'
DATA_TYPES = frozenset({'text', 'schema-json', 'tool-arguments', 'json-data', 'opaque', 'media-url', 'control'})
APP_GROUPS = frozenset({
    'REQUEST-930-APPLICATION-ATTACK-LFI', 'REQUEST-931-APPLICATION-ATTACK-RFI',
    'REQUEST-932-APPLICATION-ATTACK-RCE', 'REQUEST-933-APPLICATION-ATTACK-PHP',
    'REQUEST-941-APPLICATION-ATTACK-XSS', 'REQUEST-942-APPLICATION-ATTACK-SQLI',
    'REQUEST-944-APPLICATION-ATTACK-JAVA',
})
APP_RULES = {'REQUEST-921-PROTOCOL-ATTACK': frozenset({'921110', '921130'})}
# AppGWは中間wildcardを扱えないため、この2用途だけ配備名の親パスへ適用します。
# 操作の署名は下のcatalogを正本とし、モデル一覧からWAFの範囲を作りません。
MODEL_WAF_PATHS = {
    'g-images': '/models/openai-images/v1/deployments/*',
    'g-transcribe': '/models/openai-audio/v1/deployments/*',
}


def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def load_contracts(root=ROOT):
    """Read a public, environment-independent catalog and validate every type."""
    data = _read(Path(root) / CATALOG)
    if data.get('version') != 1 or not isinstance(data.get('profiles'), list):
        raise ValueError('WAF input catalog requires version 1 and profiles')
    model_routes = {route['profile']: route for route in data.get('modelOperationWafRoutes', [])}
    if len(model_routes) != len(data.get('modelOperationWafRoutes', [])) or any(
            route.get('scope') != 'gateway' or route.get('wafPath') != MODEL_WAF_PATHS.get(name)
            for name, route in model_routes.items()):
        raise ValueError('Model WAF route catalog requires unique reviewed profile scopes')
    if set(data.get('groupSets', {}).get('ai-data', [])) != APP_GROUPS:
        raise ValueError('AI data types require the seven reviewed application attack groups')
    if data.get('groupSetRuleExclusions') != {
            'ai-data': {group: sorted(rules) for group, rules in APP_RULES.items()}}:
        raise ValueError('AI data types require only the reviewed individual protocol rule exclusions')
    names = set()
    for profile in data['profiles']:
        if profile['name'] in names or profile['scope'] not in ('gateway', 'portal'):
            raise ValueError('Duplicate or invalid WAF input profile')
        names.add(profile['name'])
        if not profile.get('sources') or any(x not in data['sources'] for x in profile['sources']):
            raise ValueError('Every WAF input profile needs reviewed sources')
        list(_walk(profile['shape'], data))
        for value in profile.get('headers', {}).values():
            list(_walk(value, data))
        for override in profile.get('legacy', []):
            if override['rules'] not in data['legacyRuleSets']:
                raise ValueError('Unknown reviewed legacy rule set')
        for index, binding in enumerate(profile.get('bindings', [])):
            if 'modelOperationWafRoute' in binding:
                route = model_routes.get(binding['modelOperationWafRoute'])
                if (set(binding) != {'modelOperationWafRoute'} or not route
                        or profile['name'] != route['profile'] or profile['scope'] != route['scope']):
                    raise ValueError('Model WAF binding must reference its own reviewed route')
                profile['bindings'][index] = {key: value for key, value in route.items()
                                              if key not in ('profile', 'scope')}
        for binding in profile.get('bindings', []):
            if binding.get('kind') == 'pathModel' and 'wafPath' in binding:
                if (profile['scope'] != 'gateway'
                        or binding['wafPath'] != MODEL_WAF_PATHS.get(profile['name'])
                        or binding.get('parameter') != 'deployment'
                        or binding.get('bodyFormat') != 'multipart'
                        or binding['wafPath'] != '/' + binding['path'] + '/deployments/*'):
                    raise ValueError('Only the reviewed model operation may use its WAF deployment prefix')
    for value in data['types'].values():
        list(_walk(value, data))
    return data


def _walk(node, catalog, prefix='', stack=()):
    """Expand object/array/union/ref composition, rejecting unclassified leaves."""
    if not isinstance(node, dict):
        raise ValueError('WAF wire type must be an object')
    if 'ref' in node:
        ref = node['ref']
        if set(node) != {'ref'} or ref in stack or ref not in catalog['types']:
            raise ValueError('Invalid or recursive WAF wire type reference')
        yield from _walk(catalog['types'][ref], catalog, prefix, (*stack, ref))
        return
    kind = node.get('kind')
    if kind == 'object':
        if not isinstance(node.get('properties'), dict):
            raise ValueError('WAF object needs explicit properties')
        for name, value in node['properties'].items():
            if not isinstance(name, str) or not name or '.' in name:
                # Literal dotted metadata keys are allowed only when explicitly
                # reviewed; the WAF emits the same dotted selector either way.
                if name != 'x-codex-turn-metadata':
                    raise ValueError('Invalid WAF wire property')
            yield from _walk(value, catalog, prefix + ('.' if prefix else '') + name, stack)
    elif kind == 'array':
        yield from _walk(node.get('items'), catalog, prefix, stack)
    elif kind == 'union':
        if not isinstance(node.get('variants'), list) or not node['variants']:
            raise ValueError('WAF union needs explicit alternatives')
        for value in node['variants']:
            yield from _walk(value, catalog, prefix, stack)
    elif kind == 'leaf':
        if node.get('data_type') not in DATA_TYPES or node.get('groups') not in (None, 'ai-data'):
            raise ValueError('Unclassified WAF input leaf')
        if node['data_type'] == 'control' and node.get('groups'):
            raise ValueError('Control fields cannot acquire semantic data exclusions')
        yield prefix, node
    else:
        raise ValueError('Unknown WAF wire type kind')


def _fields(profile, catalog):
    fields = []
    for header, shape in [(None, profile['shape']), *profile.get('headers', {}).items()]:
        for path, leaf in _walk(shape, catalog, header or ''):
            if not path:
                raise ValueError('Root-level unbounded data exclusions are not allowed')
            groups = catalog['groupSets'].get(leaf.get('groups'), [])
            variables = ('RequestArgValues', 'RequestArgKeys') if leaf.get('descendants') else (
                'RequestHeaderValues' if header else 'RequestArgValues',)
            for variable in variables:
                entry = {
                    'selector': path + ('.' if leaf.get('descendants') else ''),
                    'matchVariable': variable,
                    'selectorMatchOperator': 'StartsWith' if leaf.get('descendants') else 'Equals',
                    'data_type': leaf['data_type'], 'groups': list(groups),
                    'sources': list(profile['sources']), 'acceptance': profile.get('acceptance'),
                    'waf_applicable': True,
                }
                if entry not in fields:
                    fields.append(entry)
    return fields


def contract_fields(profile_name, root=ROOT):
    """Return classified WAF selectors, including controls with empty groups.

    Consumers must filter ``groups`` when checking generated data exclusions.
    Classification itself is not evidence that a provider accepts a feature.
    """
    catalog = load_contracts(root)
    profile = next((p for p in catalog['profiles'] if p['name'] == profile_name), None)
    if profile is None:
        raise ValueError('Unknown WAF input profile')
    return _fields(profile, catalog)


def _apis(root):
    return [_read(p) for p in sorted((Path(root) / 'apps/api-gateway/apis').glob('*.json'))]


def _operation(api, binding):
    if (api.get('name') != binding['api'] or api.get('path') != binding.get('path')
            or api.get('apiType', 'http') != binding.get('apiType', 'http')):
        return None
    for op in api.get('operations', []):
        constraint = api.get('authorization', {}).get('operationConstraints', {}).get(op['name'], {})
        # API normalization makes the documented omitted JSON default explicit.
        # Accept that one canonical transformation, never an arbitrary MIME or
        # operation-kind change on a custom API sharing this public path.
        body_format = constraint.get('bodyFormat')
        if binding.get('bodyFormat') is None and body_format == 'json':
            body_format = None
        if (op['name'], op.get('method'), op.get('urlTemplate'), constraint.get('kind'),
                body_format, tuple(constraint.get('contentTypes') or [])) == (
                binding['operation'], binding['method'], binding['urlTemplate'], binding.get('kind'),
                binding.get('bodyFormat'), tuple(binding.get('contentTypes') or [])) and (
                'parameter' not in binding or constraint.get('parameter') == binding['parameter']):
            return op, constraint
    return None


def model_operation_waf_path(api, operation, constraint, root=ROOT):
    """正式catalogの操作署名に一致した場合だけ、承認済みの末尾パターンを返す。"""
    catalog = load_contracts(root)
    for profile in catalog['profiles']:
        expected = MODEL_WAF_PATHS.get(profile['name'])
        if not expected or profile['scope'] != 'gateway':
            continue
        for binding in profile.get('bindings', []):
            if binding.get('kind') != 'pathModel' or binding.get('wafPath') != expected:
                continue
            matched = _operation(api, binding)
            if matched and matched == (operation, constraint):
                return expected
    return None


def profile_paths(profile, root=ROOT, apis=None):
    """正式な操作契約から、完全パスと承認済み2用途の末尾パターンを作る。"""
    if profile['scope'] == 'portal':
        return list(profile['portalPaths'])
    definitions = _apis(root) if apis is None else apis
    paths = []
    for binding in profile['bindings']:
        for api in definitions:
            if 'mcpPath' in binding:
                if api.get('name') == binding['api'] and api.get('mcp', {}).get('path') == binding['mcpPath']:
                    paths.append('/' + binding['mcpPath'].strip('/') + '/mcp')
                continue
            matched = _operation(api, binding)
            if not matched:
                continue
            operation, constraint = matched
            path = '/' + api['path'].strip('/') + binding['urlTemplate']
            if binding.get('signedPattern'):
                paths.append(binding['signedPattern'])
            elif binding.get('kind') == 'pathModel' and binding.get('wafPath'):
                if model_operation_waf_path(api, operation, constraint, root) == binding['wafPath']:
                    paths.append(binding['wafPath'])
            elif binding.get('wafPath'):
                paths.append(binding['wafPath'])
            elif '{deployment}' in path:
                paths.extend(path.replace('{deployment}', model) for model in constraint.get('allowedModels', [])
                             if isinstance(model, str) and re.fullmatch(r'[A-Za-z0-9_.-]+', model))
            elif re.fullmatch(r'/[A-Za-z0-9_./-]+', path):
                paths.append(path)
    return sorted(set(paths))


def _merge_groups(target, additions):
    for group in additions:
        existing = next((g for g in target if g['ruleGroupName'] == group['ruleGroupName']), None)
        if existing is None:
            target.append(copy.deepcopy(group))
        elif 'rules' not in existing or 'rules' not in group:
            existing.pop('rules', None)
        else:
            existing['rules'] = [{'ruleId': rule} for rule in sorted(
                {r['ruleId'] for r in existing['rules']} | {r['ruleId'] for r in group['rules']})]
    target.sort(key=lambda g: g['ruleGroupName'])


def generated_manifest(root=ROOT, apis=None):
    catalog = load_contracts(root)
    disabled = catalog['disabledGatewayProfiles']
    gateway = {p['name'] for p in catalog['profiles'] if p['scope'] == 'gateway'}
    if (not isinstance(disabled, list) or not all(isinstance(name, str) for name in disabled)
            or len(set(disabled)) != len(disabled) or not set(disabled) <= gateway | {'g-speech'}):
        raise ValueError('Body inspection settings require distinct Gateway profiles')
    result = {'version': 2, 'profiles': []}
    for source in catalog['profiles']:
        profile = {'name': source['name'], 'scope': source['scope'],
                   'paths': profile_paths(source, root, apis), 'exclusions': []}
        if not profile['paths']:
            continue
        result['profiles'].append(profile)
        if source['name'] in disabled:
            # Body selectors can also match query arguments. Keep the route, omit the selectors.
            if source.get('legacy') or source.get('headers'):
                raise ValueError('Body inspection disabled profiles require no field overrides')
            continue
        entries = {}
        for field in _fields(source, catalog):
            if field['groups']:
                key = (field['matchVariable'], field['selectorMatchOperator'], field['selector'])
                entries.setdefault(key, [])
                _merge_groups(entries[key], [{'ruleGroupName': group} for group in field['groups']])
                _merge_groups(entries[key], [
                    {'ruleGroupName': group, 'rules': [{'ruleId': rule} for rule in rules]}
                    for group, rules in catalog['groupSetRuleExclusions']['ai-data'].items()])
        # Compatibility exceptions are explicit, finite and independent of the
        # common AI data exclusions. They never turn control fields into data.
        for override in source.get('legacy', []):
            key = (override['variable'], override['operator'], override['selector'])
            entries.setdefault(key, [])
            _merge_groups(entries[key], catalog['legacyRuleSets'][override['rules']])
        for (variable, operator, selector), groups in sorted(entries.items()):
            profile['exclusions'].append({
                'matchVariable': variable, 'selectorMatchOperator': operator, 'selector': selector,
                'exclusionManagedRuleSets': [{'ruleSetType': 'OWASP', 'ruleSetVersion': '3.2',
                                             'ruleGroups': groups}],
            })
        if len(profile['exclusions']) > 200:
            raise ValueError('Rendered WAF policy exceeds the 200 exclusion limit')
    return result


def _route_intersects_model_prefix(route, pattern):
    """公開templateが2用途の親パスに入り得るかを、大小文字を区別せず確認する。"""
    prefix_parts = pattern[:-1].strip('/').split('/')
    route_parts = route.strip('/').split('/')
    for index, expected in enumerate(prefix_parts):
        if index >= len(route_parts):
            return False
        part = route_parts[index]
        before_wildcard = part.split('*', 1)[0]
        expression = ''.join('[^/]+' if re.fullmatch(r'\{[^{}]+\}', token) else re.escape(token)
                             for token in re.split(r'(\{[^{}]+\})', before_wildcard))
        if '*' in part:
            # 任意suffixを持つ公開操作が入り得る場合は、自動で同じ用途に分類しません。
            return re.match(expression, expected, flags=re.IGNORECASE) is not None
        if not re.fullmatch(expression, expected, flags=re.IGNORECASE):
            return False
    return len(route_parts) > len(prefix_parts) or route.endswith('/')


def require_unique_body_paths(apis, paths):
    """App GatewayはHTTPメソッドやqueryで本文検査を切り替えられない。"""
    exact = {path.casefold() for path in paths if '*' not in path}
    seen = set()
    for api in apis:
        prefix = '/' + str(api.get('path', '')).strip('/')
        for operation in api.get('operations', []):
            route = prefix + str(operation.get('urlTemplate', '')).split('?', 1)[0]
            key = route.casefold()
            if key in exact:
                if key in seen:
                    raise ValueError('An uninspected WAF path is shared by multiple operations')
                seen.add(key)


def require_source_routes(apis, root=ROOT):
    """Keep parameter overrides consistent with the static Bicep route asset.

    The two reviewed deployment prefixes do not depend on model-list changes.
    A changed operation or another HTTP/MCP entry under either prefix requires
    a WAF scope review. Other finite routes keep their canonical-source check.
    """
    canonical = {p['name']: set(p['paths']) for p in generated_manifest(root)['profiles']}
    selected = generated_manifest(root, apis=apis)
    disabled = load_contracts(root)['disabledGatewayProfiles']
    require_unique_body_paths(apis, (path for profile in selected['profiles'] if profile['name'] in disabled
                                     for path in profile['paths']))
    for profile in selected['profiles']:
        if not set(profile['paths']) <= canonical.get(profile['name'], set()):
            raise ValueError('Declare new deployment routes in the canonical API definition and regenerate the WAF manifest')
    tuned = {path for paths in canonical.values() for path in paths if '*' not in path}
    matched = {path for profile in selected['profiles'] for path in profile['paths']}
    for api in apis:
        mcp_path = api.get('mcp', {}).get('path')
        if isinstance(mcp_path, str) and any(_route_intersects_model_prefix(
                '/' + mcp_path.strip('/') + '/mcp', pattern) for pattern in MODEL_WAF_PATHS.values()):
            raise ValueError('A MCP entry intersects a model WAF prefix; review its WAF scope before deployment')
        for operation in api.get('operations', []):
            path = '/' + str(api.get('path', '')).strip('/') + str(operation.get('urlTemplate', ''))
            constraint = api.get('authorization', {}).get('operationConstraints', {}).get(operation.get('name'), {})
            for pattern in MODEL_WAF_PATHS.values():
                if _route_intersects_model_prefix(path, pattern) and (
                        model_operation_waf_path(api, operation, constraint, root) != pattern
                        or pattern not in matched):
                    raise ValueError('A WAF-tuned route has a changed API input contract or overlaps a model WAF prefix; review its canonical operation and MIME before deployment')
            paths = [path.replace('{deployment}', m) for m in constraint.get('allowedModels', [])
                     if isinstance(m, str) and re.fullmatch(r'[A-Za-z0-9_.-]+', m)] if '{deployment}' in path else [path]
            if any(value in tuned and value not in matched for value in paths):
                raise ValueError('A WAF-tuned route has a changed API input contract; review its canonical operation and MIME before deployment')
    return selected


def approved_group_scopes(root=ROOT):
    """Validation permissions derive from exactly the types used for rendering."""
    catalog = load_contracts(root)
    return {p['name']: {'scope': p['scope'], 'paths': frozenset(profile_paths(p, root)),
                        'fields': frozenset((f['matchVariable'], f['selectorMatchOperator'], f['selector'])
                                           for f in _fields(p, catalog) if f['groups'])}
            for p in catalog['profiles']}


def catalog_apis(root, public_bindings):
    """モデル候補は試験用の一覧にのみ展開し、WAFの適用範囲は操作の契約から決める。"""
    capabilities = load_model_capabilities(Path(root) / 'apps/foundry/model-capabilities.json')
    return apply_model_capabilities(_apis(root), capabilities, public_bindings, include_limits=False)


def contract_inventory(root=ROOT):
    """All current model × operation × transport rows; model IDs are test inputs."""
    catalog = load_contracts(root)
    public_bindings = _read(Path(root) / 'apps/api-gateway/public-bindings.json')['bindings']
    bindings = [(p['name'], b) for p in catalog['profiles'] for b in p.get('bindings', [])]
    result = []
    for api in catalog_apis(root, public_bindings):
        for op in api.get('operations', []):
            constraint = api.get('authorization', {}).get('operationConstraints', {}).get(op['name'], {})
            profiles = sorted({name for name, b in bindings if 'operation' in b and _operation(api, b)
                               and b['operation'] == op['name']})
            transport = 'websocket' if api.get('apiType') == 'websocket' else 'http'
            frame = next((t for t in catalog['transportContracts'] if t['api'] == api['name']), None)
            protocol = any(_operation(api, b) and b['operation'] == op['name']
                           for b in catalog.get('protocolOperations', []))
            declared = bool(profiles or transport == 'websocket' and frame or protocol)
            if not declared:
                raise ValueError('Unreviewed published operation: ' + api['name'] + '/' + op['name'])
            models = list(constraint.get('allowedModels', []))
            if constraint.get('model'):
                models.append(constraint['model'])
            models.extend(model for profile in constraint.get('profiles', [])
                          for model in profile.get('allowedModels', []))
            models.extend(api.get('websocket', {}).get('allowedModels', []))
            models.extend(api.get('websocket', {}).get('session', {}).get('models', []))
            bound_model = api.get('websocket', {}).get('queryParameters', {}).get('model')
            if isinstance(bound_model, str) and bound_model.startswith('__') and bound_model.endswith('__'):
                bound_model = public_bindings.get(bound_model[2:-2])
            if bound_model:
                models.append(bound_model)
            models = sorted(set(models)) or [None]
            for model in models:
                result.append({'api': api['name'], 'operation': op['name'], 'model': model,
                               'method': op['method'], 'urlTemplate': op['urlTemplate'],
                               'transport': transport, 'bodyFormat': constraint.get('bodyFormat'),
                               'kind': constraint.get('kind'), 'profiles': profiles,
                               'api_version': constraint.get('apiVersion'),
                               'contentTypes': copy.deepcopy(constraint.get('contentTypes', [])),
                               'backendUrlTemplate': op.get('backendUrlTemplate'),
                               'waf_applicable': transport == 'http' or bool(profiles)})
    return result



def render(root=ROOT, *, check=False):
    # Inventory completeness is a separate gate from exclusion generation.
    contract_inventory(root)
    value = generated_manifest(root)
    path = Path(root) / MANIFEST
    rendered = json.dumps(value, indent=2, ensure_ascii=False) + '\n'
    if check:
        if path.read_text(encoding='utf-8') != rendered:
            raise ValueError('WAF manifest drift: run scripts/validation/waf_contracts.py --write and review the diff')
    else:
        path.write_text(rendered, encoding='utf-8')
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--write', action='store_true')
    args = parser.parse_args(argv)
    try:
        value = render(check=args.check)
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.exit(1, str(error) + '\n')
    print(json.dumps({'status': 'checked' if args.check else 'rendered', 'profiles': len(value['profiles'])}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
