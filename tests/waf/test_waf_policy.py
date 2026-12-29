"""Data exclusions retain Prevention and remain confined to finite published paths."""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from tests import REPOSITORY

ROOT = REPOSITORY
from operations.waf_policy import (exclusion, load_manifest, selected_profiles, published_paths,
                        desired_policy, reconcile, canonical_gateway, canonical_policy,
                        RESERVED_POLICY_KEYS, exclusion_is_covered, plan)
from validation.waf_contracts import contract_fields, APP_GROUPS
from deployment.helpers.portal_gateway import portal_session_exclusions, _writable_policy
from deployment.helpers.waf_names import (DATA_POLICY_KEYS, POLICY_KEYS,
                                           policy_id as waf_policy_id, policy_name)
from deployment.helpers.waf_body import ai_body_settings, ai_content_type_profile, DISABLED_GATEWAY_PROFILES
from tests.waf.test_gateway_callback_waf import CONFIG, GATEWAY_ID, BASE_ID, POOL, BACKEND, REWRITE, gateway, policy, api_mapping

CHAT = '/models/openai/v1/chat/completions'


def gateway_with_auth_path():
    source = gateway(path_based=True)
    api_mapping(source)['pathRules'][0]['properties']['firewallPolicy'] = {'id': waf_policy_id(CONFIG, 'g-auth')}
    return source


def configuration():
    value = copy.deepcopy(CONFIG)
    value['apiDefinitions'] = [{'name': 'openai-inference-v1', 'path': 'models/openai/v1', 'operations': [
        {'name': 'chat-completions', 'method': 'POST', 'urlTemplate': '/chat/completions'}],
        'authorization': {'operationConstraints': {'chat-completions': {'kind': 'bodyModel', 'profiles': [
            {'modalities': ['text', 'image', 'audio']}]}}}}]
    return value


def manifest():
    return {'version': 2, 'profiles': [{'name': 'g-chat-completions', 'scope': 'gateway', 'paths': [CHAT],
        'exclusions': []}]}


def inspected_configuration():
    config = configuration()
    config['apiDefinitions'] = [{'name': 'pii-v1', 'path': 'tools/pii/v1', 'operations': [
        {'name': 'redact', 'method': 'POST', 'urlTemplate': '/redact'}]}]
    return config


def inspected_manifest():
    return {'version': 2, 'profiles': [{'name': 'g-pii-rest', 'scope': 'gateway', 'paths': ['/tools/pii/v1/redact'],
        'exclusions': [exclusion('text', 'REQUEST-942-APPLICATION-ATTACK-SQLI', ['942100'])]}]}


def media_data_exclusion(selector):
    value = exclusion(selector, 'REQUEST-941-APPLICATION-ATTACK-XSS', ['941130'])
    value['exclusionManagedRuleSets'][0]['ruleGroups'] = [
        {'ruleGroupName': 'REQUEST-921-PROTOCOL-ATTACK', 'rules': [{'ruleId': '921110'}, {'ruleId': '921130'}]},
        *({'ruleGroupName': name} for name in sorted(APP_GROUPS))]
    return value


def text_data_exclusion(selector, match_variable='RequestArgValues', operator='Equals'):
    """The current WAF contract for explicitly approved text and schema fields."""
    expected = media_data_exclusion(selector)
    expected.update(matchVariable=match_variable, selectorMatchOperator=operator)
    groups = expected['exclusionManagedRuleSets'][0]['ruleGroups']
    enforcement = [{'ruleId': '920270'}, {'ruleId': '920271'}]
    if match_variable == 'RequestArgKeys':
        groups[0]['rules'].append({'ruleId': '921150'})
    else:
        enforcement.insert(0, {'ruleId': '920230'})
    groups[:0] = [
        {'ruleGroupName': 'Known-CVEs', 'rules': [{'ruleId': '800100'}]},
        {'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT', 'rules': enforcement},
    ]
    return expected


class ArmMemory:
    def __init__(self, gateway_value=None, policies=None, subresource_metadata=False, empty_group_rules=False):
        self.resources = {GATEWAY_ID: gateway_value or gateway(), BASE_ID: policy()}
        self.resources.update(policies or {})
        self.calls = []
        self.conflict = False
        self.subresource_metadata = subresource_metadata
        self.empty_group_rules = empty_group_rules

    def request(self, method, path, body=None, headers=None):
        identifier = path.split('?', 1)[0]
        self.calls.append((method, identifier, copy.deepcopy(body), headers))
        current = self.resources.get(identifier)
        if method == 'GET':
            if not current:
                return {'statusCode': 404}
            value = copy.deepcopy(current)
            if self.empty_group_rules:
                for item in value.get('properties', {}).get('managedRules', {}).get('exclusions', []):
                    for rule_set in item.get('exclusionManagedRuleSets', []):
                        for group in rule_set.get('ruleGroups', []):
                            group.setdefault('rules', [])
            if self.subresource_metadata and identifier == GATEWAY_ID:
                def decorate(item, location):
                    if isinstance(item, dict):
                        if isinstance(item.get('name'), str) and isinstance(item.get('properties'), dict):
                            item.setdefault('id', location + '/' + item['name'])
                            item.setdefault('type', 'Microsoft.Network/applicationGateways/inlineResource')
                        for key, nested in item.items():
                            decorate(nested, location + '/' + key)
                    elif isinstance(item, list):
                        for nested in item:
                            decorate(nested, location)
                decorate(value, identifier)
            return {'statusCode': 200, 'body': value}
        if method == 'PUT':
            if self.conflict or (current and headers.get('If-Match') != current['etag']):
                return {'statusCode': 412}
            value = copy.deepcopy(body)
            value.update(id=identifier, name=identifier.rsplit('/', 1)[-1], etag='"updated"')
            value['type'] = ('Microsoft.Network/applicationGateways' if identifier == GATEWAY_ID
                             else 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies')
            value['properties']['provisioningState'] = 'Succeeded'
            self.resources[identifier] = value
            return {'statusCode': 202}
        raise AssertionError(method)


class PolicyRefreshingMemory(ArmMemory):
    """関連WAF更新によるGateway ETag変更と外部変更を合成する。"""
    def __init__(self, effect=None):
        super().__init__()
        self.effect = effect
        self.parent_updates = 0

    def request(self, method, path, body=None, headers=None):
        result = super().request(method, path, body, headers)
        if method == 'PUT' and path.split('?', 1)[0] != GATEWAY_ID and result['statusCode'] == 202:
            self.parent_updates += 1
            parent = self.resources[GATEWAY_ID]
            parent['etag'] = '"related-policy-' + str(self.parent_updates) + '"'
            if self.effect:
                self.effect(parent)
        return result


class BacklinkMemory(PolicyRefreshingMemory):
    """実際の規則追加に合わせ、AzureのGET専用逆参照を再計算する。"""
    def request(self, method, path, body=None, headers=None):
        result = super().request(method, path, body, headers)
        if method == 'GET' and path.split('?', 1)[0] == GATEWAY_ID and result['statusCode'] == 200:
            props = result['body']['properties']
            links = [{'id': GATEWAY_ID + '/urlPathMaps/' + mapping['name'] + '/pathRules/' + rule['name']}
                     for mapping in props['urlPathMaps']
                     for rule in mapping['properties'].get('pathRules', [])]
            for name in ('backendAddressPools', 'backendHttpSettingsCollection', 'rewriteRuleSets'):
                for item in props[name]:
                    item['properties']['pathRules'] = copy.deepcopy(links)
        return result


class DataWafTests(unittest.TestCase):
    def test_exclusion_order_is_comparison_only_and_preserves_values_and_duplicates(self):
        original = policy()
        first = exclusion('synthetic-first', 'REQUEST-941-APPLICATION-ATTACK-XSS', ['941130'])
        second = exclusion('synthetic-second', 'REQUEST-942-APPLICATION-ATTACK-SQLI', ['942430'])
        original['properties']['managedRules']['exclusions'] = [first, second]
        reordered = copy.deepcopy(original)
        reordered['properties']['managedRules']['exclusions'].reverse()
        self.assertEqual(canonical_policy(original), canonical_policy(reordered))
        self.assertEqual(original['properties']['managedRules']['exclusions'], [first, second])
        self.assertEqual(reordered['properties']['managedRules']['exclusions'], [second, first])
        for change in ('selector', 'rule', 'duplicate', 'override', 'unknown-key'):
            value = copy.deepcopy(reordered)
            entries = value['properties']['managedRules']['exclusions']
            if change == 'selector': entries[0]['selector'] += '-different'
            elif change == 'rule': entries[0]['exclusionManagedRuleSets'][0]['ruleGroups'][0]['rules'][0]['ruleId'] = '942440'
            elif change == 'duplicate': entries.append(copy.deepcopy(entries[0]))
            elif change == 'override': value['properties']['managedRules']['managedRuleSets'][0]['ruleGroupOverrides'] = [{'ruleGroupName': 'REQUEST-941-APPLICATION-ATTACK-XSS'}]
            else: entries[0]['unknown'] = True
            with self.subTest(change=change):
                self.assertNotEqual(canonical_policy(original), canonical_policy(value))

    def test_manifest_keys_match_their_gateway_or_portal_scope(self):
        for name, scope in [('p-generate', 'gateway'), ('g-chat-completions', 'portal'),
                            ('chat-text', 'gateway'), ('g--chat', 'gateway')]:
            value = manifest()
            value['profiles'][0].update(name=name, scope=scope)
            with self.subTest(name=name, scope=scope), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'manifest.json'
                path.write_text(json.dumps(value), encoding='utf-8')
                with self.assertRaises(ValueError):
                    load_manifest(path)

    def test_data_profiles_cannot_overwrite_any_reserved_protocol_policy(self):
        for name in RESERVED_POLICY_KEYS:
            value = manifest()
            value['profiles'][0].update(name=name, scope='gateway' if name.startswith('g-') else 'portal')
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'manifest.json'
                path.write_text(json.dumps(value), encoding='utf-8')
                with self.assertRaises(ValueError):
                    load_manifest(path)
                with self.assertRaises(ValueError):
                    reconcile(configuration(), None, manifest=value)

    def test_data_profiles_reject_unlisted_policy_keys(self):
        for name in ('g-unlisted', 'p-unlisted'):
            value = manifest()
            value['profiles'][0].update(name=name, scope='gateway' if name.startswith('g-') else 'portal')
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    selected_profiles(configuration(), manifest=value)
                with self.assertRaises(ValueError):
                    reconcile(configuration(), None, manifest=value)
                with self.assertRaises(ValueError):
                    policy_name(CONFIG, name)

    def test_standard_profiles_keep_the_approved_path_specific_exclusions(self):
        profiles = {item['name']: item for item in load_manifest()['profiles']}
        self.assertEqual(set(profiles), {
            'g-chat-completions', 'g-responses', 'g-embeddings', 'g-rerank', 'g-decision',
            'g-images', 'g-transcribe', 'g-realtime', 'g-live', 'g-pii-rest', 'g-pii-mcp',
            'g-document-status', 'g-realtime-ticket',
            'p-generate', 'p-embeddings', 'p-rerank', 'p-decision', 'p-images',
            'p-speech', 'p-realtime', 'p-document-upload', 'p-pii-redact',
            'p-document-status'})
        self.assertEqual(set(profiles), DATA_POLICY_KEYS)
        self.assertEqual(POLICY_KEYS, DATA_POLICY_KEYS | RESERVED_POLICY_KEYS)
        self.assertEqual(len(POLICY_KEYS), 29)
        expected = {'g-pii-rest': {'text'}, 'g-pii-mcp': {'params.arguments.text'},
                    'p-pii-redact': {'text'}}
        for name, selectors in expected.items():
            profile = profiles[name]
            with self.subTest(profile=name):
                self.assertEqual(len(profile['paths']), 2 if name == 'p-pii-redact' else 1)
                self.assertEqual({entry['selector'] for entry in profile['exclusions']}, selectors)
        self.assertEqual(set(profiles['g-embeddings']['paths']),
                         {'/models/cohere/v1/embed', '/models/openai-embeddings/v1/embeddings'})
        self.assertEqual(profiles['g-pii-rest']['paths'], ['/tools/pii/v1/redact'])
        self.assertEqual(profiles['g-pii-mcp']['paths'], ['/tools/pii-v1-mcp/mcp'])
        self.assertEqual(set(profiles['p-pii-redact']['paths']),
                         {'/api/tools/pii', '/api/tools/pii-mcp'})

    def test_body_inspection_is_limited_to_the_declared_gateway_profiles(self):
        expected = {'g-responses', 'g-chat-completions', 'g-embeddings', 'g-rerank',
                    'g-images', 'g-transcribe', 'g-decision'}
        self.assertEqual(DISABLED_GATEWAY_PROFILES, expected | {'g-speech'})
        base = policy()
        for profile in load_manifest()['profiles']:
            name = profile['name']
            with self.subTest(profile=name):
                configured = desired_policy(base, profile, configuration())['properties']
                settings = configured['policySettings']
                self.assertEqual((settings['state'], settings['mode']), ('Enabled', 'Prevention'))
                self.assertEqual(settings['logScrubbing'], base['properties']['policySettings']['logScrubbing'])
                self.assertIs(settings['requestBodyCheck'], name not in expected)
                if name in expected:
                    self.assertEqual(profile['scope'], 'gateway')
                    self.assertEqual(profile['exclusions'], [])
                    self.assertEqual(configured['managedRules']['exclusions'], base['properties']['managedRules']['exclusions'])
                    if name == 'g-transcribe':
                        self.assertEqual(configured['customRules'], base['properties']['customRules'])
                    else:
                        self.assertEqual(configured['customRules'][:-1], base['properties']['customRules'])
                        self.assertEqual(configured['customRules'][-1]['name'], 'coreAiContentType')
                        self.assertEqual(configured['customRules'][-1]['action'], 'Block')
                else:
                    self.assertTrue(profile['exclusions'])
        self.assertEqual(base, policy())

    def test_plan_displays_body_inspection_and_preserves_inspected_exclusions(self):
        for config, value, check in [(configuration(), manifest(), False),
                                     (inspected_configuration(), inspected_manifest(), True)]:
            self.assertEqual(plan(config, scopes=('gateway',), manifest=value)['profiles'],
                             [{**value['profiles'][0], 'requestBodyCheck': check}])

    def test_no_body_check_requires_canonical_input_and_paths_without_exclusions(self):
        for changes in [{'paths': ['/other']}, {'paths': [CHAT, '/other']}, {'scope': 'portal'},
                        {'name': 'g-pii-rest'}, {'name': 'g-responses'},
                        {'exclusions': [text_data_exclusion('messages.content')]}]:
            value = manifest()
            value['profiles'][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                selected_profiles(configuration(), manifest=value)
        for field, changed in [('name', 'another-operation'), ('method', 'GET')]:
            config = configuration()
            config['apiDefinitions'][0]['operations'][0][field] = changed
            with self.subTest(field=field), self.assertRaises(ValueError):
                selected_profiles(config, manifest=manifest())

    def test_ai_group_update_preserves_existing_exclusions_with_one_owned_policy_write(self):
        old = inspected_manifest()
        current = copy.deepcopy(old)
        current['version'] = 2
        current['profiles'][0]['exclusions'][0]['exclusionManagedRuleSets'][0]['ruleGroups'][0].pop('rules')
        config, transport = inspected_configuration(), ArmMemory()
        reconcile(config, transport, scopes=('gateway',), manifest=old)
        before = copy.deepcopy(transport.resources)
        transport.calls.clear()
        result = reconcile(config, transport, scopes=('gateway',), manifest=current)
        identifier = waf_policy_id(config, 'g-pii-rest')
        self.assertEqual((result['policyUpdates'], result['gatewayUpdated'], result['azureWrites']), (1, False, 1))
        writes = [call for call in transport.calls if call[0] == 'PUT']
        self.assertEqual([(call[1], call[3]) for call in writes], [(identifier, {'If-Match': '"updated"'})])
        for resource_id in before:
            if resource_id != identifier:
                self.assertEqual(transport.resources[resource_id], before[resource_id])
        old_properties, new_properties = before[identifier]['properties'], transport.resources[identifier]['properties']
        for name in ('policySettings', 'customRules'):
            self.assertEqual(new_properties[name], old_properties[name])
        self.assertEqual(new_properties['managedRules']['managedRuleSets'], old_properties['managedRules']['managedRuleSets'])
        upgraded = current['profiles'][0]['exclusions'][0]
        self.assertIn(upgraded, new_properties['managedRules']['exclusions'])
        self.assertTrue(exclusion_is_covered(old['profiles'][0]['exclusions'][0], upgraded))
        transport.calls.clear()
        self.assertEqual(reconcile(config, transport, scopes=('gateway',), manifest=current)['azureWrites'], 0)
        self.assertFalse(any(call[0] == 'PUT' for call in transport.calls))
        # Removing part of a live exclusion is not an implicit rollback.
        with self.assertRaisesRegex(ValueError, 'Represent the existing path-specific WAF exclusion'):
            reconcile(config, transport, scopes=('gateway',), manifest=old)
        self.assertFalse(any(call[0] == 'PUT' for call in transport.calls))

    def test_manifest_groups_require_version_two_and_approved_field_route_and_category(self):
        good = inspected_manifest()
        good['version'] = 2
        entry = good['profiles'][0]['exclusions'][0]
        entry['exclusionManagedRuleSets'][0]['ruleGroups'][0].pop('rules')
        self.assertEqual(selected_profiles(inspected_configuration(), manifest=good), good['profiles'])
        changes = {
            'version-one': lambda d: d.update(version=1),
            'other-profile': lambda d: d['profiles'][0].update(name='g-images'),
            'neighbor-route': lambda d: d['profiles'][0].update(paths=[CHAT + '/neighbor']),
            'extra-route': lambda d: d['profiles'][0]['paths'].append('/unpublished'),
            'model': lambda d: d['profiles'][0]['exclusions'][0].update(selector='model'),
            'media-control': lambda d: d['profiles'][0]['exclusions'][0].update(selector='messages.content.image_url.detail'),
            'key': lambda d: d['profiles'][0]['exclusions'][0].update(matchVariable='RequestArgKeys'),
            'wide-prefix': lambda d: d['profiles'][0]['exclusions'][0].update(selector='messages.', selectorMatchOperator='StartsWith'),
            'unknown-property': lambda d: d['profiles'][0]['exclusions'][0].update(unapproved=True),
        }
        for name, change in changes.items():
            value = copy.deepcopy(good)
            change(value)
            with self.subTest(change=name), self.assertRaises(ValueError):
                selected_profiles(inspected_configuration(), manifest=value)
        for group in ('REQUEST-920-PROTOCOL-ENFORCEMENT', 'REQUEST-921-PROTOCOL-ATTACK',
                      'REQUEST-949-BLOCKING-EVALUATION', 'REQUEST-980-CORRELATION', 'Known-CVEs',
                      'REQUEST-943-UNAPPROVED', 'REQUEST-942-UNAPPROVED'):
            value = copy.deepcopy(good)
            value['profiles'][0]['exclusions'][0]['exclusionManagedRuleSets'][0]['ruleGroups'] = [{'ruleGroupName': group}]
            with self.subTest(group=group), self.assertRaises(ValueError):
                selected_profiles(inspected_configuration(), manifest=value)

    def test_manifest_rejects_ambiguous_empty_duplicate_and_unscoped_group_forms(self):
        good = inspected_manifest()
        good['version'] = 2
        for change in ('empty-rules', 'null-rules', 'duplicate-group', 'duplicate-rule',
                       'duplicate-selector', 'all-groups', 'missing-groups', 'other-rule-set', 'group-extra-property'):
            value = copy.deepcopy(good)
            entry = value['profiles'][0]['exclusions'][0]
            rule_set = entry['exclusionManagedRuleSets'][0]
            group = rule_set['ruleGroups'][0]
            if change == 'empty-rules': group['rules'] = []
            elif change == 'null-rules': group['rules'] = None
            elif change == 'duplicate-group': rule_set['ruleGroups'].append(copy.deepcopy(group))
            elif change == 'duplicate-rule': group['rules'].append(copy.deepcopy(group['rules'][0]))
            elif change == 'duplicate-selector': value['profiles'][0]['exclusions'].append(copy.deepcopy(entry))
            elif change == 'all-groups': rule_set['ruleGroups'] = []
            elif change == 'missing-groups': rule_set.pop('ruleGroups')
            elif change == 'other-rule-set': rule_set['ruleSetVersion'] = '2.2'
            else: group['unapproved'] = True
            with self.subTest(change=change), self.assertRaises(ValueError):
                selected_profiles(inspected_configuration(), manifest=value)

    def test_common_compatibility_exclusions_reject_new_fields_and_whole_protocol_group(self):
        profile = inspected_manifest()['profiles'][0]
        original = profile['exclusions'][0]
        for group in ({'ruleGroupName': 'REQUEST-944-APPLICATION-ATTACK-JAVA'},
                      {'ruleGroupName': 'REQUEST-921-PROTOCOL-ATTACK',
                       'rules': [{'ruleId': '921110'}, {'ruleId': '921130'}]}):
            entry = copy.deepcopy(original)
            entry['exclusionManagedRuleSets'][0]['ruleGroups'] = [copy.deepcopy(group)]
            good = {'version': 2, 'profiles': [{**copy.deepcopy(profile), 'exclusions': [entry]}]}
            selected_profiles(inspected_configuration(), manifest=good)
            for change in ('control', 'neighbor', 'variable', 'parent', 'route', 'whole-protocol'):
                value = copy.deepcopy(good)
                current = value['profiles'][0]['exclusions'][0]
                if change == 'control':
                    current['selector'] = 'model'
                elif change == 'neighbor':
                    current['selector'] += '_extra'
                elif change == 'variable':
                    current['matchVariable'] = 'RequestArgKeys'
                elif change == 'parent':
                    current.update(selector='input.', selectorMatchOperator='StartsWith')
                elif change == 'route':
                    value['profiles'][0]['paths'][0] += '/neighbor'
                else:
                    current['exclusionManagedRuleSets'][0]['ruleGroups'] = [
                        {'ruleGroupName': 'REQUEST-921-PROTOCOL-ATTACK'}]
                with self.subTest(group=group['ruleGroupName'], change=change), self.assertRaises(ValueError):
                    selected_profiles(inspected_configuration(), manifest=value)

    def test_group_coverage_never_silently_changes_an_existing_scope(self):
        old = exclusion('input.output.text', 'REQUEST-933-APPLICATION-ATTACK-PHP', ['933151', '933180'])
        whole = copy.deepcopy(old)
        whole['exclusionManagedRuleSets'][0]['ruleGroups'][0].pop('rules')
        self.assertTrue(exclusion_is_covered(old, whole))
        self.assertFalse(exclusion_is_covered(whole, old))
        for change in ('selector', 'operator', 'variable', 'version', 'category', 'extra-rule', 'unscoped'):
            candidate = copy.deepcopy(whole)
            existing = copy.deepcopy(old)
            if change == 'selector': candidate['selector'] = 'input.content.text'
            elif change == 'operator': candidate['selectorMatchOperator'] = 'StartsWith'
            elif change == 'variable': candidate['matchVariable'] = 'RequestArgKeys'
            elif change == 'version': candidate['exclusionManagedRuleSets'][0]['ruleSetVersion'] = '3.1'
            elif change == 'category': candidate['exclusionManagedRuleSets'][0]['ruleGroups'][0]['ruleGroupName'] = 'REQUEST-942-APPLICATION-ATTACK-SQLI'
            elif change == 'extra-rule': existing['exclusionManagedRuleSets'][0]['ruleGroups'].append({'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT', 'rules': [{'ruleId': '920230'}]})
            else: existing.pop('exclusionManagedRuleSets')
            with self.subTest(change=change):
                self.assertFalse(exclusion_is_covered(existing, candidate))
        fewer = copy.deepcopy(old)
        fewer['exclusionManagedRuleSets'][0]['ruleGroups'][0]['rules'].pop()
        self.assertFalse(exclusion_is_covered(old, fewer))
        self.assertTrue(exclusion_is_covered(fewer, old))

    def test_schema_prefix_coverage_respects_variables_and_field_boundaries(self):
        exact = exclusion('text.format.schema.properties.code.description',
                          'REQUEST-933-APPLICATION-ATTACK-PHP', ['933180'])
        prefix = copy.deepcopy(exact)
        prefix.update(selector='text.format.schema.', selectorMatchOperator='StartsWith')
        prefix['exclusionManagedRuleSets'][0]['ruleGroups'][0].pop('rules')
        self.assertTrue(exclusion_is_covered(exact, prefix))
        narrower = copy.deepcopy(exact)
        narrower.update(selector='text.format.schema.properties.', selectorMatchOperator='StartsWith')
        self.assertTrue(exclusion_is_covered(narrower, prefix))
        self.assertFalse(exclusion_is_covered(prefix, narrower))
        for selector, operator, variable in (
                ('text.format.schema', 'Equals', 'RequestArgValues'),
                ('text.format.schema_sibling.code', 'Equals', 'RequestArgValues'),
                ('text.format.schema.properties.code.description', 'Contains', 'RequestArgValues'),
                ('text.format.schema.properties.code.description', 'Equals', 'RequestArgKeys')):
            changed = copy.deepcopy(exact)
            changed.update(selector=selector, selectorMatchOperator=operator, matchVariable=variable)
            with self.subTest(selector=selector, operator=operator, variable=variable):
                self.assertFalse(exclusion_is_covered(changed, prefix))
        old_protocol = copy.deepcopy(exact)
        old_protocol['exclusionManagedRuleSets'][0]['ruleGroups'].append({
            'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT', 'rules': [{'ruleId': '920230'}]})
        self.assertFalse(exclusion_is_covered(old_protocol, prefix))

    def test_manifest_rejects_wildcard_duplicate_scope_and_unscoped_rules(self):
        for change in ('path', 'duplicate', 'global', 'aggregate', 'selector'):
            value = inspected_manifest()
            item = value['profiles'][0]
            if change == 'path': item['paths'] = ['/models/*']
            elif change == 'duplicate': value['profiles'].append({**copy.deepcopy(item), 'name': 'g-responses'})
            elif change == 'global': item['exclusions'][0].pop('exclusionManagedRuleSets')
            elif change == 'aggregate': item['exclusions'][0]['exclusionManagedRuleSets'][0]['ruleGroups'][0]['rules'] = [{'ruleId': '949110'}]
            else: item['exclusions'][0]['selector'] = ''
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'manifest.json'
                path.write_text(json.dumps(value), encoding='utf-8')
                with self.assertRaises(ValueError): load_manifest(path)

    def test_startswith_requires_a_complete_field_boundary(self):
        for selector, allowed in [('input', False), ('mess', False), ('state.', True), ('schema.', True)]:
            value = inspected_manifest()
            item = value['profiles'][0]['exclusions'][0]
            item.update(selectorMatchOperator='StartsWith', selector=selector)
            with self.subTest(selector=selector), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'manifest.json'
                path.write_text(json.dumps(value), encoding='utf-8')
                if allowed:
                    self.assertEqual(load_manifest(path), value)
                else:
                    with self.assertRaises(ValueError):
                        load_manifest(path)

    def test_log4j_exclusion_requires_exact_known_cve_group_and_rule(self):
        for group, rule, valid in [('Known-CVEs', '800100', True), ('Known-CVEs', '800110', False),
                                   ('Known-CVEs', '942100', False), ('REQUEST-942-APPLICATION-ATTACK-SQLI', '800100', False)]:
            value = inspected_manifest()
            value['profiles'][0]['exclusions'] = [exclusion('text', group, [rule])]
            with self.subTest(group=group, rule=rule), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'manifest.json'
                path.write_text(json.dumps(value), encoding='utf-8')
                if valid:
                    self.assertEqual(load_manifest(path), value)
                else:
                    with self.assertRaises(ValueError):
                        load_manifest(path)

    def test_finite_deployment_expansion_and_unpublished_paths_are_filtered(self):
        config = configuration()
        api = config['apiDefinitions'][0]
        api['operations'].append({'name': 'legacy-chat', 'method': 'POST', 'urlTemplate': '/deployments/{deployment}/chat/completions'})
        api['authorization']['operationConstraints']['legacy-chat'] = {'allowedModels': ['a', 'b', '../unsafe']}
        api['mcp'] = {'path': 'tools/pii-v1-mcp'}
        paths = published_paths(config)
        self.assertIn('/tools/pii-v1-mcp/mcp', paths)
        self.assertIn('/models/openai/v1/deployments/a/chat/completions', paths)
        self.assertIn('/models/openai/v1/deployments/b/chat/completions', paths)
        self.assertFalse(any('unsafe' in value or '{' in value for value in paths))
        value = inspected_manifest()
        value['profiles'][0]['paths'] = [CHAT, '/unpublished']
        self.assertEqual(selected_profiles(config, manifest=value)[0]['paths'], [CHAT])

    def test_plan_and_external_policy_make_no_azure_calls(self):
        config = configuration()
        self.assertEqual(reconcile(config, None, manifest=manifest(), execute=False)['azureWrites'], 0)
        config['gateway']['existingWafPolicyId'] = '/external/policy'
        self.assertEqual(reconcile(config, None, manifest=manifest())['status'], 'external-policy-skipped')

    def test_basic_route_preserves_backend_rewrite_and_other_host_with_manifest_exclusions(self):
        transport = ArmMemory()
        before = copy.deepcopy(transport.resources[GATEWAY_ID])
        result = reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
        self.assertEqual(result['azureWrites'], 2)
        updated = transport.resources[GATEWAY_ID]
        mapping = api_mapping(updated)
        self.assertEqual(mapping['defaultRewriteRuleSet'], REWRITE)
        self.assertEqual(mapping['pathRules'][0]['properties'], {
            'paths': [CHAT], 'firewallPolicy': {'id': waf_policy_id(CONFIG, 'g-chat-completions')},
            'backendAddressPool': POOL, 'backendHttpSettings': BACKEND, 'rewriteRuleSet': REWRITE})
        self.assertEqual(updated['properties']['urlPathMaps'][0], before['properties']['urlPathMaps'][0])
        for key in ('httpListeners', 'rewriteRuleSets', 'backendAddressPools', 'backendHttpSettingsCollection'):
            self.assertEqual(updated['properties'][key], before['properties'][key])
        configured = transport.resources[waf_policy_id(CONFIG, 'g-chat-completions')]['properties']
        self.assertEqual(configured['policySettings'], ai_body_settings(policy()['properties']['policySettings'], 'g-chat-completions'))
        self.assertEqual(configured['customRules'][:-1], policy()['properties']['customRules'])
        self.assertEqual(configured['customRules'][-1]['name'], 'coreAiContentType')
        self.assertEqual(configured['customRules'][-1]['action'], 'Block')
        selectors = {item['selector'] for item in configured['managedRules']['exclusions']}
        self.assertEqual(selectors, {'Existing'})
        writes = [item for item in transport.calls if item[0] == 'PUT']
        self.assertEqual(writes[0][3], {'If-None-Match': '*'})
        self.assertEqual(writes[1][3], {'If-Match': '"gateway-v1"'})
        transport.calls.clear()
        again = reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
        self.assertEqual(again['azureWrites'], 0)
        self.assertFalse(any(item[0] == 'PUT' for item in transport.calls))

    def test_updating_ai_policy_body_limits_preserves_base_and_routes(self):
        transport = ArmMemory()
        value = manifest()
        reconcile(configuration(), transport, scopes=('gateway',), manifest=value)
        identifier = waf_policy_id(CONFIG, 'g-chat-completions')
        old = transport.resources[identifier]['properties']
        old['policySettings'] = copy.deepcopy(policy()['properties']['policySettings'])
        before = copy.deepcopy(transport.resources)
        transport.calls.clear()
        result = reconcile(configuration(), transport, scopes=('gateway',), manifest=value)
        self.assertEqual((result['policyUpdates'], result['gatewayUpdated'], result['azureWrites']), (1, False, 1))
        after = transport.resources[identifier]['properties']
        self.assertEqual(after['policySettings'], ai_body_settings(before[identifier]['properties']['policySettings'], 'g-chat-completions'))
        self.assertEqual(after['managedRules'], before[identifier]['properties']['managedRules'])
        self.assertEqual(after['customRules'], before[identifier]['properties']['customRules'])
        for resource_id, resource in before.items():
            if resource_id != identifier:
                self.assertEqual(transport.resources[resource_id], resource)
        transport.calls.clear()
        self.assertEqual(reconcile(configuration(), transport, scopes=('gateway',), manifest=value)['azureWrites'], 0)
        self.assertFalse(any(call[0] == 'PUT' for call in transport.calls))

    def test_splits_existing_data_path_rule_without_duplicate_path_or_lost_neighbor(self):
        source = gateway_with_auth_path()
        media_id = waf_policy_id(CONFIG, 'g-pii-rest')
        media = copy.deepcopy(policy())
        media.update(id=media_id, name=policy_name(CONFIG, 'g-pii-rest'))
        api_mapping(source)['pathRules'].append({'name': 'shared-data', 'properties': {
            'paths': [CHAT, '/other-model/chat/completions'], 'firewallPolicy': {'id': media_id},
            'backendAddressPool': POOL, 'backendHttpSettings': BACKEND, 'rewriteRuleSet': REWRITE}})
        transport = ArmMemory(source, {media_id: media})
        value = manifest()
        reconcile(configuration(), transport, scopes=('gateway',), manifest=value)
        rules = api_mapping(transport.resources[GATEWAY_ID])['pathRules']
        self.assertEqual(sum(CHAT in item['properties']['paths'] for item in rules), 1)
        old = next(item for item in rules if item['name'] == 'shared-data')
        self.assertEqual(old['properties']['paths'], ['/other-model/chat/completions'])
        self.assertEqual(reconcile(configuration(), transport, scopes=('gateway',), manifest=value)['azureWrites'], 0)

    def test_prevention_and_body_inspection_cannot_be_relaxed(self):
        for key, value in [('mode', 'Detection'), ('state', 'Disabled'), ('requestBodyCheck', False)]:
            base = policy()
            base['properties']['policySettings'][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                desired_policy(base, manifest()['profiles'][0], configuration())

    def test_etag_conflict_stops_before_gateway_write(self):
        transport = ArmMemory()
        transport.conflict = True
        with self.assertRaisesRegex(ValueError, '412'):
            reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
        self.assertFalse(any(method == 'PUT' and target == GATEWAY_ID for method, target, _, _ in transport.calls))

    def test_policy_update_can_advance_gateway_etag_without_repeating_writes(self):
        transport = PolicyRefreshingMemory()
        result = reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
        self.assertEqual(result['azureWrites'], 2)
        self.assertEqual(transport.parent_updates, 1)
        gateway_puts = [call for call in transport.calls if call[0] == 'PUT' and call[1] == GATEWAY_ID]
        self.assertEqual(len(gateway_puts), 1)
        self.assertEqual(gateway_puts[0][3], {'If-Match': '"related-policy-1"'})
        position = transport.calls.index(gateway_puts[0])
        self.assertEqual(transport.calls[position - 1][:2], ('GET', GATEWAY_ID))
        transport.calls.clear()
        self.assertEqual(reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())['azureWrites'], 0)
        self.assertFalse(any(call[0] == 'PUT' for call in transport.calls))

    def test_gateway_drift_during_policy_update_stops_before_gateway_put(self):
        def drift(parent):
            parent.setdefault('tags', {})['synthetic-external-change'] = 'preserved'
        transport = PolicyRefreshingMemory(drift)
        with self.assertRaisesRegex(ValueError, 'changed before WAF routing update'):
            reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
        self.assertEqual(transport.parent_updates, 1)
        self.assertFalse(any(call[0] == 'PUT' and call[1] == GATEWAY_ID for call in transport.calls))
        self.assertEqual(transport.resources[GATEWAY_ID]['tags']['synthetic-external-change'], 'preserved')

    def test_fresh_gateway_identity_state_and_etag_are_required_before_put(self):
        for effect in (
            lambda parent: parent.update(id=GATEWAY_ID + '-neighbor'),
            lambda parent: parent['properties'].update(provisioningState='Updating'),
            lambda parent: parent.pop('etag'),
        ):
            with self.subTest(effect=effect):
                transport = PolicyRefreshingMemory(effect)
                with self.assertRaises(ValueError):
                    reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
                self.assertEqual(transport.parent_updates, 1)
                self.assertFalse(any(call[0] == 'PUT' and call[1] == GATEWAY_ID for call in transport.calls))

    def test_arm_subresource_ids_complete_polling_and_do_not_cause_a_second_put(self):
        transport = ArmMemory(subresource_metadata=True)
        first = reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest(), timeout=1)
        self.assertTrue(first['gatewayUpdated'])
        self.assertEqual(first['azureWrites'], 2)
        transport.calls.clear()
        again = reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest(), timeout=1)
        self.assertEqual(again['azureWrites'], 0)
        self.assertFalse(any(item[0] == 'PUT' for item in transport.calls))

    def test_gateway_canonicalization_keeps_policy_backend_and_rewrite_reference_ids(self):
        source = gateway(path_based=True)
        before = copy.deepcopy(source)
        normalized = canonical_gateway(source)
        self.assertEqual(source, before)
        for key in ('firewallPolicy', 'backendAddressPool', 'backendHttpSettings', 'rewriteRuleSet'):
            changed = copy.deepcopy(source)
            rule = api_mapping(changed)['pathRules'][0]['properties']
            rule[key] = {'id': '/another/reference'}
            self.assertNotEqual(canonical_gateway(changed), normalized)

    def test_derived_gateway_path_rule_backlinks_converge_without_another_put(self):
        transport = BacklinkMemory()
        result = reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest(), timeout=1)
        self.assertEqual(result['azureWrites'], 2)
        written = next(call[2] for call in transport.calls if call[:2] == ('PUT', GATEWAY_ID))
        current = transport.request('GET', GATEWAY_ID)['body']
        for name in ('backendAddressPools', 'backendHttpSettingsCollection', 'rewriteRuleSets'):
            self.assertEqual(len(written['properties'][name][0]['properties']['pathRules']), 1)
            self.assertEqual(len(current['properties'][name][0]['properties']['pathRules']), 2)
        self.assertEqual(canonical_gateway(written), canonical_gateway(current))
        transport.calls.clear()
        self.assertEqual(reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())['azureWrites'], 0)
        self.assertFalse(any(call[0] == 'PUT' for call in transport.calls))

    def test_gateway_backlink_normalization_keeps_real_routes_and_unknown_shapes(self):
        source = gateway(path_based=True)
        observed = copy.deepcopy(source)
        collections = ('backendAddressPools', 'backendHttpSettingsCollection', 'rewriteRuleSets')
        backlink = {'id': GATEWAY_ID + '/urlPathMaps/pathmap-protocols/pathRules/existing-api'}
        for name in collections:
            observed['properties'][name][0]['properties']['pathRules'] = [copy.deepcopy(backlink)]
        before = copy.deepcopy(observed)
        self.assertEqual(canonical_gateway(observed), canonical_gateway(source))
        self.assertEqual(observed, before)
        for name in collections:
            for links in (None, {}, 'unverified', [{'id': backlink['id'], 'extra': True}], [{'id': None}],
                          [{'id': backlink['id'] + '-unknown'}], [{'id': '/unowned/pathRules/existing-api'}]):
                changed = copy.deepcopy(observed)
                changed['properties'][name][0]['properties']['pathRules'] = links
                with self.subTest(collection=name, links=links):
                    self.assertNotEqual(canonical_gateway(changed), canonical_gateway(source))
        for change in ('actual-rule', 'backend', 'settings', 'rewrite', 'other-location'):
            changed = copy.deepcopy(observed)
            props = changed['properties']
            if change == 'actual-rule': api_mapping(changed)['pathRules'][0]['properties']['paths'] = ['/changed']
            elif change == 'backend': props['backendAddressPools'][0]['properties']['backendAddresses'] = [{'fqdn': 'backend.example.invalid'}]
            elif change == 'settings': props['backendHttpSettingsCollection'][0]['properties']['port'] = 444
            elif change == 'rewrite': props['rewriteRuleSets'][0]['properties']['rewriteRules'] = []
            else: props['pathRules'] = [copy.deepcopy(backlink)]
            with self.subTest(change=change):
                self.assertNotEqual(canonical_gateway(changed), canonical_gateway(source))

    def test_policy_canonicalization_is_comparison_only_and_keeps_other_differences(self):
        expected = policy()
        entry = exclusion('messages.content', 'REQUEST-942-APPLICATION-ATTACK-SQLI', ['942100'])
        entry['exclusionManagedRuleSets'][0]['ruleGroups'][0].pop('rules')
        expected['properties']['managedRules']['exclusions'].append(entry)
        observed = copy.deepcopy(expected)
        group = observed['properties']['managedRules']['exclusions'][-1]['exclusionManagedRuleSets'][0]['ruleGroups'][0]
        group['rules'] = []
        before = copy.deepcopy(observed)
        self.assertEqual(canonical_policy(observed), canonical_policy(expected))
        self.assertEqual(observed, before)
        normalized_entry = observed['properties']['managedRules']['exclusions'][-1]
        self.assertTrue(exclusion_is_covered(normalized_entry, entry))
        finite = exclusion('messages.content', 'REQUEST-942-APPLICATION-ATTACK-SQLI', ['942100'])
        self.assertFalse(exclusion_is_covered(normalized_entry, finite))
        self.assertIn('rules', _writable_policy(observed)['properties']['managedRules']['exclusions'][-1]
                      ['exclusionManagedRuleSets'][0]['ruleGroups'][0])
        for rules in ([{'ruleId': '942100'}], None, {}, False):
            changed = copy.deepcopy(observed)
            changed['properties']['managedRules']['exclusions'][-1]['exclusionManagedRuleSets'][0]['ruleGroups'][0]['rules'] = rules
            with self.subTest(rules=rules):
                self.assertNotEqual(canonical_policy(changed), canonical_policy(expected))
        for change in ('group-property', 'other-group', 'other-rule-set', 'mode', 'custom-rule', 'override'):
            changed = copy.deepcopy(observed)
            props = changed['properties']
            rule_set = props['managedRules']['exclusions'][-1]['exclusionManagedRuleSets'][0]
            if change == 'group-property': rule_set['ruleGroups'][0]['unapproved'] = True
            elif change == 'other-group': rule_set['ruleGroups'][0]['ruleGroupName'] = 'REQUEST-920-PROTOCOL-ENFORCEMENT'
            elif change == 'other-rule-set': rule_set['ruleSetVersion'] = '3.1'
            elif change == 'mode': props['policySettings']['mode'] = 'Detection'
            elif change == 'custom-rule': props['customRules'] = []
            else: props['managedRules']['managedRuleSets'][0]['ruleGroupOverrides'] = [{'ruleGroupName': 'REQUEST-942-APPLICATION-ATTACK-SQLI', 'rules': []}]
            with self.subTest(change=change):
                self.assertNotEqual(canonical_policy(changed), canonical_policy(expected))
        # An empty rule list outside the precise exclusion branch is not removed.
        for name, version in (('REQUEST-920-PROTOCOL-ENFORCEMENT', '3.2'),
                              ('REQUEST-942-APPLICATION-ATTACK-SQLI', '3.1')):
            with_empty = copy.deepcopy(observed)
            rs = with_empty['properties']['managedRules']['exclusions'][-1]['exclusionManagedRuleSets'][0]
            rs['ruleSetVersion'] = version
            rs['ruleGroups'][0]['ruleGroupName'] = name
            without_empty = copy.deepcopy(with_empty)
            without_empty['properties']['managedRules']['exclusions'][-1]['exclusionManagedRuleSets'][0]['ruleGroups'][0].pop('rules')
            self.assertNotEqual(canonical_policy(with_empty), canonical_policy(without_empty))

    def test_body_setting_update_removes_only_owned_fields_with_one_etag_write(self):
        config, transport = configuration(), ArmMemory(empty_group_rules=True)
        value = manifest()
        reconcile(config, transport, scopes=('gateway',), manifest=value)
        identifier = waf_policy_id(config, 'g-chat-completions')
        current = transport.resources[identifier]['properties']
        current['policySettings']['requestBodyCheck'] = True
        current['managedRules']['exclusions'].append(text_data_exclusion('messages.content'))
        before = copy.deepcopy(transport.resources)
        transport.calls.clear()
        result = reconcile(config, transport, scopes=('gateway',), manifest=value)
        self.assertEqual((result['policyUpdates'], result['gatewayUpdated'], result['azureWrites']), (1, False, 1))
        writes = [call for call in transport.calls if call[0] == 'PUT']
        self.assertEqual([(call[1], call[3]) for call in writes], [(identifier, {'If-Match': '"updated"'})])
        expected = before[identifier]['properties']
        expected['policySettings']['requestBodyCheck'] = False
        expected['managedRules']['exclusions'].pop()
        self.assertEqual(transport.resources, before)
        transport.calls.clear()
        self.assertEqual(reconcile(config, transport, scopes=('gateway',), manifest=value)['azureWrites'], 0)
        self.assertFalse(any(call[0] == 'PUT' for call in transport.calls))

    def test_shared_policy_and_unrecognized_argument_exclusions_fail_before_writes(self):
        for change in ('path', 'other-map', 'listener', 'backlink', 'selector', 'group', 'control', 'variable',
                       'rule', 'duplicate', 'custom-exclusion', 'unrecognized-setting'):
            config, transport = configuration(), ArmMemory()
            reconcile(config, transport, scopes=('gateway',), manifest=manifest())
            identifier = waf_policy_id(config, 'g-chat-completions')
            source = transport.resources[GATEWAY_ID]
            current = transport.resources[identifier]['properties']
            current['policySettings']['requestBodyCheck'] = True
            if change == 'path':
                api_mapping(source)['pathRules'][0]['properties']['paths'].append('/other')
            elif change == 'other-map':
                source['properties']['urlPathMaps'][0]['properties']['pathRules'][0]['properties']['firewallPolicy'] = {'id': identifier}
            elif change == '********':
                source['properties']['httpListeners'].append({'name': 'other', 'properties': {'firewallPolicy': {'id': identifier}}})
            elif change == 'backlink':
                current['pathBasedRules'] = [{'id': GATEWAY_ID + '/urlPathMaps/other/pathRules/unknown'}]
            elif change == 'unrecognized-setting':
                current['managedRules']['futureProtection'] = {'keep': True}
            else:
                item = text_data_exclusion('messages.content')
                groups = item['exclusionManagedRuleSets'][0]['ruleGroups']
                if change == 'selector': item['selector'] = 'unknown'
                elif change == 'variable': item['matchVariable'] = 'RequestHeaderValues'
                elif change == 'control': item['selector'] = 'model'
                elif change == 'group': groups.append({'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT'})
                elif change == 'duplicate': groups.append(copy.deepcopy(groups[0]))
                elif change == 'custom-exclusion': current['policySettings']['requestBodyCheck'] = False
                else: groups[0]['rules'][0]['ruleId'] = '949110'
                current['managedRules']['exclusions'].append(item)
            transport.calls.clear()
            with self.subTest(change=change), self.assertRaises(ValueError):
                reconcile(config, transport, scopes=('gateway',), manifest=manifest())
            self.assertFalse(any(call[0] == 'PUT' for call in transport.calls))

    def test_normalized_group_readback_converges_on_final_deadline_check(self):
        current = inspected_manifest()
        current['version'] = 2
        current['profiles'][0]['exclusions'][0]['exclusionManagedRuleSets'][0]['ruleGroups'][0].pop('rules')
        transport = ArmMemory(empty_group_rules=True)
        result = reconcile(inspected_configuration(), transport, scopes=('gateway',), manifest=current, timeout=0)
        self.assertEqual((result['policyUpdates'], result['gatewayUpdated'], result['azureWrites']), (1, True, 2))
        transport.calls.clear()
        self.assertEqual(reconcile(inspected_configuration(), transport, scopes=('gateway',), manifest=current, timeout=0)['azureWrites'], 0)

    def test_partial_profile_then_full_manifest_preserves_existing_path_order(self):
        config, value = configuration(), manifest()
        other = copy.deepcopy(value['profiles'][0])
        other.update(name='g-responses', paths=['/models/openai/v1/responses'])
        config['apiDefinitions'][0]['operations'].append(
            {'name': 'responses-create', 'method': 'POST', 'urlTemplate': '/responses'})
        config['apiDefinitions'][0]['authorization']['operationConstraints']['responses-create'] = {'kind': 'statelessResponses'}
        transport = ArmMemory(subresource_metadata=True)
        reconcile(config, transport, scopes=('gateway',), manifest=value, timeout=1)
        reconcile(config, transport, scopes=('gateway',), manifest={'version': 2, 'profiles': [other]}, timeout=1)
        before = copy.deepcopy(transport.resources[GATEWAY_ID])
        transport.calls.clear()
        value['profiles'].append(other)
        result = reconcile(config, transport, scopes=('gateway',), manifest=value, timeout=1)
        self.assertEqual(result['azureWrites'], 0)
        self.assertEqual(transport.resources[GATEWAY_ID], before)
        self.assertFalse(any(item[0] == 'PUT' for item in transport.calls))

    def test_existing_exact_profile_moves_before_covering_wildcard_only_once(self):
        seed = ArmMemory()
        reconcile(configuration(), seed, scopes=('gateway',), manifest=manifest())
        source = copy.deepcopy(seed.resources[GATEWAY_ID])
        mapping = api_mapping(source)
        exact = mapping['pathRules'].pop(0)
        def route(name, paths):
            return {'name': name, 'properties': {
                'paths': paths, 'firewallPolicy': {'id': BASE_ID},
                'backendAddressPool': POOL, 'backendHttpSettings': BACKEND, 'rewriteRuleSet': REWRITE}}
        unrelated = route('unrelated', ['/other/*'])
        covering = route('covering', ['/MODELS/*'])
        trailing = route('trailing', ['/last/*'])
        mapping['pathRules'] = [unrelated, covering, exact, trailing]
        identifier = waf_policy_id(CONFIG, 'g-chat-completions')
        transport = ArmMemory(source, {identifier: seed.resources[identifier]})
        result = reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
        self.assertEqual(result['azureWrites'], 1)
        self.assertEqual(result['policyUpdates'], 0)
        self.assertTrue(result['gatewayUpdated'])
        rules = api_mapping(transport.resources[GATEWAY_ID])['pathRules']
        self.assertEqual(rules, [unrelated, exact, covering, trailing])
        transport.calls.clear()
        again = reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
        self.assertEqual(again['azureWrites'], 0)
        self.assertFalse(any(item[0] == 'PUT' for item in transport.calls))


    def _deadline_case(self, target_kind, final_state='Succeeded', mismatch=False):
        seed = ArmMemory()
        reconcile(configuration(), seed, scopes=('gateway',), manifest=manifest())
        policy_id = waf_policy_id(CONFIG, 'g-chat-completions')
        source = copy.deepcopy(seed.resources[GATEWAY_ID])
        existing = copy.deepcopy(seed.resources[policy_id])
        target = policy_id if target_kind == 'policy' else GATEWAY_ID
        if target_kind == 'policy':
            existing['properties']['managedRules']['exclusions'] = []
        else:
            mapping = api_mapping(source)
            mapping['pathRules'] = [item for item in mapping['pathRules'] if item['name'] != 'waf-data-g-chat-completions']
        clock = [0]

        class AtDeadline(ArmMemory):
            def __init__(self):
                super().__init__(source, {policy_id: existing})
                self.written = False
                self.after_put_get_times = []

            def request(self, method, path, body=None, headers=None):
                result = super().request(method, path, body, headers)
                identifier = path.split('?', 1)[0]
                if method == 'PUT' and identifier == target:
                    self.written = True
                elif method == 'GET' and identifier == target and self.written:
                    self.after_put_get_times.append(clock[0])
                    final = len(self.after_put_get_times) > 1
                    result['body']['properties']['provisioningState'] = final_state if final else 'Updating'
                    if final and mismatch:
                        if target_kind == 'policy':
                            result['body']['properties']['policySettings']['requestBodyCheck'] = True
                        else:
                            result['body']['properties']['backendHttpSettingsCollection'][0]['properties']['port'] = 81
                return result

        transport = AtDeadline()

        def sleep(seconds):
            clock[0] += seconds

        def run():
            return reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest(),
                             timeout=1, sleep=sleep, monotonic=lambda: clock[0])
        return transport, run

    def _assert_one_put_and_one_final_get(self, transport):
        self.assertEqual(len([item for item in transport.calls if item[0] == 'PUT']), 1)
        self.assertEqual(transport.after_put_get_times, [0, 10])

    def test_deadline_final_get_accepts_only_succeeded_and_exact_configuration(self):
        for target in ('policy', 'gateway'):
            with self.subTest(target=target):
                transport, run = self._deadline_case(target)
                self.assertEqual(run()['azureWrites'], 1)
                self._assert_one_put_and_one_final_get(transport)

    def test_deadline_final_get_still_rejects_configuration_mismatch(self):
        for target in ('policy', 'gateway'):
            with self.subTest(target=target):
                transport, run = self._deadline_case(target, mismatch=True)
                with self.assertRaisesRegex(ValueError, 'pending; provisioningState=Succeeded; configurationMismatch=true'):
                    run()
                self._assert_one_put_and_one_final_get(transport)

    def test_deadline_final_get_still_rejects_failed_and_canceled(self):
        for target in ('policy', 'gateway'):
            for state in ('Failed', 'Canceled'):
                with self.subTest(target=target, state=state):
                    transport, run = self._deadline_case(target, final_state=state)
                    with self.assertRaisesRegex(ValueError, 'failed; provisioningState=' + state):
                        run()
                    self._assert_one_put_and_one_final_get(transport)

    def test_deadline_diagnostics_keep_unknown_state_value_private(self):
        transport, run = self._deadline_case('gateway', final_state='synthetic-provider-detail')
        with self.assertRaisesRegex(ValueError, 'pending; provisioningState=Unknown; configurationMismatch=false') as raised:
            run()
        self.assertNotIn('synthetic-provider-detail', str(raised.exception))
        self._assert_one_put_and_one_final_get(transport)

    def test_external_path_policy_is_not_replaced(self):
        source = gateway(path_based=True)
        api_mapping(source)['pathRules'].insert(0, {'name': 'enterprise', 'properties': {
            'paths': [CHAT], 'firewallPolicy': {'id': '/external/policy'},
            'backendAddressPool': POOL, 'backendHttpSettings': BACKEND}})
        transport = ArmMemory(source)
        with self.assertRaisesRegex(ValueError, 'external'):
            reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
        self.assertFalse(any(item[0] == 'PUT' for item in transport.calls))

    def test_policy_ownership_requires_an_exact_current_id(self):
        other_config = copy.deepcopy(CONFIG)
        other_config['services']['apimInstanceId'] = 'def456'
        external = [BASE_ID.replace('wafpol-g-base-', 'wafpol-g-unlisted-'),
                    BASE_ID.replace('wafpol-g-base-', 'wafpol-p-unlisted-'),
                    waf_policy_id(CONFIG, 'p-base'), waf_policy_id(other_config, 'g-chat-completions')]
        for identifier in external:
            source = gateway(path_based=True)
            api_mapping(source)['pathRules'].insert(0, {'name': 'unowned', 'properties': {
                'paths': [CHAT], 'firewallPolicy': {'id': identifier},
                'backendAddressPool': POOL, 'backendHttpSettings': BACKEND}})
            transport = ArmMemory(source)
            with self.subTest(identifier=identifier), self.assertRaisesRegex(ValueError, 'external'):
                reconcile(configuration(), transport, scopes=('gateway',), manifest=manifest())
            self.assertFalse(any(item[0] == 'PUT' for item in transport.calls))

    def test_owned_source_protection_differences_stop_before_writes(self):
        identifier = waf_policy_id(CONFIG, 'g-chat-completions')
        for change in ('settings', 'scrubbing', 'custom', 'overrides'):
            source = gateway_with_auth_path()
            api_mapping(source)['pathRules'].insert(0, {'name': 'media', 'properties': {
                'paths': [CHAT], 'firewallPolicy': {'id': identifier},
                'backendAddressPool': POOL, 'backendHttpSettings': BACKEND}})
            current = policy()
            current.update(id=identifier, name=policy_name(CONFIG, 'g-chat-completions'))
            properties = current['properties']
            properties.pop('applicationGateways')
            if change == 'settings':
                properties['policySettings']['requestBodyCheck'] = False
            elif change == 'scrubbing':
                properties['policySettings'] = ai_body_settings(properties['policySettings'])
                properties['policySettings']['logScrubbing'] = {'state': 'Disabled'}
            elif change == 'custom':
                properties['customRules'] = []
            else:
                properties['managedRules']['managedRuleSets'][0]['ruleGroupOverrides'] = [{
                    'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT',
                    'rules': [{'ruleId': '920470', 'state': 'Disabled'}]}]
            transport = ArmMemory(source, {identifier: current})
            value = manifest()
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'differs|differ'):
                reconcile(configuration(), transport, scopes=('gateway',), manifest=value)
            self.assertFalse(any(item[0] == 'PUT' for item in transport.calls))

    def test_existing_field_alias_is_rejected_without_any_write(self):
        identifier = waf_policy_id(CONFIG, 'g-chat-completions')
        source = gateway_with_auth_path()
        api_mapping(source)['pathRules'].insert(0, {'name': 'existing-data', 'properties': {
            'paths': [CHAT], 'firewallPolicy': {'id': identifier},
            'backendAddressPool': POOL, 'backendHttpSettings': BACKEND, 'rewriteRuleSet': REWRITE}})
        current = policy()
        current.update(id=identifier, name=policy_name(CONFIG, 'g-chat-completions'))
        current['properties'].pop('applicationGateways')
        current['properties']['managedRules']['exclusions'].append(exclusion(
            'messages.content', 'REQUEST-942-APPLICATION-ATTACK-SQLI', ['942100'], 'RequestArgNames'))
        transport = ArmMemory(source, {identifier: current})
        value = manifest()
        with self.assertRaisesRegex(ValueError, 'Represent the existing path-specific WAF exclusion'):
            reconcile(configuration(), transport, scopes=('gateway',), manifest=value)
        self.assertFalse(any(item[0] == 'PUT' for item in transport.calls))

    def test_gateway_and_portal_merged_paths_each_use_one_policy_and_remain_idempotent(self):
        manifest_source = load_manifest()
        profiles = {p['name']: p for p in manifest_source['profiles']}
        for name, scope in [('g-embeddings', 'gateway'), ('p-pii-redact', 'portal'),
                            ('g-images', 'gateway'), ('p-images', 'portal'), ('p-embeddings', 'portal')]:
            config, source = configuration(), gateway()
            profile = profiles[name]
            config['apiDefinitions'] = [{'path': path.rsplit('/', 1)[0].lstrip('/'), 'operations': [{
                'name': 'operation', 'method': 'POST', 'urlTemplate': '/' + path.rsplit('/', 1)[1]}]}
                for path in profile['paths']]
            if name in ('g-images', 'g-embeddings'):
                from catalog.standard_apis import infrastructure_api_definitions
                config['apiDefinitions'] = infrastructure_api_definitions([])
            if scope == 'portal':
                config['portal'] = {'publicHostName': 'portal.example.test'}
                properties = source['properties']
                properties['httpListeners'].append({'name': 'portal-https', 'properties': {
                    'protocol': 'Https', 'hostName': 'portal.example.test',
                    'firewallPolicy': {'id': waf_policy_id(CONFIG, 'p-base')}}})
                properties['requestRoutingRules'][1]['properties']['httpListener'] = {
                    'id': GATEWAY_ID + '/httpListeners/portal-https'}
                mapping = properties['urlPathMaps'][0]['properties']
                pool = {'id': GATEWAY_ID + '/backendAddressPools/bepool-portal'}
                backend = {'id': GATEWAY_ID + '/backendHttpSettingsCollection/behttp-portal'}
                mapping.update(defaultBackendAddressPool=pool, defaultBackendHttpSettings=backend)
                mapping['pathRules'][0]['properties'].update(backendAddressPool=pool, backendHttpSettings=backend)
            transport = ArmMemory(source, empty_group_rules=name in ('g-images', 'p-images', 'g-embeddings', 'p-embeddings'))
            value = {'version': manifest_source['version'], 'profiles': [profile]}
            with self.subTest(profile=name):
                first = reconcile(config, transport, scopes=(scope,), manifest=value)
                self.assertEqual(first['policyUpdates'], 1)
                identifier = waf_policy_id(config, name)
                self.assertEqual(transport.resources[identifier]['name'], policy_name(config, name))
                maps = transport.resources[GATEWAY_ID]['properties']['urlPathMaps']
                rules = [rule for item in maps for rule in item['properties']['pathRules']
                         if rule['name'] == 'waf-data-' + name]
                self.assertEqual(len(rules), 1)
                self.assertEqual(rules[0]['properties']['paths'], profile['paths'])
                self.assertEqual(rules[0]['properties']['firewallPolicy'], {'id': identifier})
                rules[0]['properties']['paths'].reverse()
                transport.calls.clear()
                self.assertEqual(reconcile(config, transport, scopes=(scope,), manifest=value)['azureWrites'], 0)
                self.assertFalse(any(item[0] == 'PUT' for item in transport.calls))

    def test_portal_profile_keeps_gateway_and_auth_callback_routing(self):
        config, source = configuration(), gateway()
        config['portal'] = {'publicHostName': 'portal.example.test'}
        properties = source['properties']
        properties['httpListeners'].append({'name': 'portal-https', 'properties': {
            'protocol': 'Https', 'hostName': 'portal.example.test',
            'firewallPolicy': {'id': waf_policy_id(CONFIG, 'p-base')}}})
        properties['requestRoutingRules'][1]['properties']['httpListener'] = {'id': GATEWAY_ID + '/httpListeners/portal-https'}
        mapping = properties['urlPathMaps'][0]['properties']
        pool = {'id': GATEWAY_ID + '/backendAddressPools/bepool-portal'}
        backend = {'id': GATEWAY_ID + '/backendHttpSettingsCollection/behttp-portal'}
        mapping.update(defaultBackendAddressPool=pool, defaultBackendHttpSettings=backend)
        mapping['pathRules'][0]['properties'].update(backendAddressPool=pool, backendHttpSettings=backend)
        before = copy.deepcopy(source)
        value = inspected_manifest()
        value['profiles'][0].update(name='p-generate', scope='portal', paths=['/api/models/text'])
        transport = ArmMemory(source)
        reconcile(config, transport, scopes=('portal',), manifest=value)
        updated = transport.resources[GATEWAY_ID]
        self.assertEqual(updated['properties']['requestRoutingRules'][0], before['properties']['requestRoutingRules'][0])
        current = updated['properties']['urlPathMaps'][0]['properties']
        self.assertEqual(current['pathRules'][1:], mapping['pathRules'])
        self.assertEqual(current['pathRules'][0]['properties']['backendAddressPool'], pool)
        self.assertEqual(updated['properties']['httpListeners'], before['properties']['httpListeners'])
        self.assertEqual(transport.resources[BASE_ID], policy())
        exclusions = transport.resources[waf_policy_id(CONFIG, 'p-generate')]['properties']['managedRules']['exclusions']
        self.assertTrue(all(item in exclusions for item in portal_session_exclusions()))
        self.assertEqual(reconcile(config, transport, scopes=('portal',), manifest=value)['azureWrites'], 0)

    def test_gateway_images_keep_mime_block_and_portal_images_keep_prompt_and_cookie(self):
        profiles = {p['name']: p for p in load_manifest()['profiles']}
        self.assertEqual(
            {path for path in profiles['g-images']['paths'] if path.startswith('/models/blackforestlabs/v1/')},
            {f'/models/blackforestlabs/v1/flux-2-{variant}/{action}'
             for variant in ('flex', 'pro') for action in ('generations', 'edits')})
        gateway_settings = desired_policy(policy(), profiles['g-images'], configuration())['properties']
        self.assertFalse(gateway_settings['policySettings']['requestBodyCheck'])
        self.assertEqual(gateway_settings['customRules'][-1]['action'], 'Block')
        self.assertEqual(profiles['p-images']['exclusions'], [text_data_exclusion('prompt')])
        configured = desired_policy(policy(), profiles['p-images'], configuration())['properties']
        self.assertTrue(configured['policySettings']['requestBodyCheck'])
        self.assertTrue(all(e in configured['managedRules']['exclusions'] for e in portal_session_exclusions()))

    def test_image_groups_require_exact_profile_scope_paths_and_prompt_value(self):
        profiles = {p['name']: p for p in load_manifest()['profiles']}
        name = 'p-images'
        good = {'version': 2, 'profiles': [profiles[name]]}
        selected_profiles(configuration(), manifest=good)
        for change in ('version', 'scope', 'reduced-paths', 'extra-path', 'wildcard-path', 'neighbor-path',
                       'input-image', 'metadata', 'model', 'key', 'prefix', 'protocol-group'):
            value = copy.deepcopy(good)
            profile = value['profiles'][0]
            prompt = next(e for e in profile['exclusions'] if e['selector'] == 'prompt')
            if change == 'version': value['version'] = 1
            elif change == 'scope': profile['scope'] = 'gateway'
            elif change == 'reduced-paths': profile['paths'].pop()
            elif change == 'extra-path': profile['paths'].append('/unapproved/images')
            elif change == 'wildcard-path': profile['paths'][0] += '/*'
            elif change == 'neighbor-path': profile['paths'][0] += '/neighbor'
            elif change == 'input-image': prompt['selector'] = 'input_image'
            elif change == 'metadata': prompt['selector'] = 'metadata'
            elif change == 'model': prompt['selector'] = 'model'
            elif change == 'key': prompt['matchVariable'] = 'RequestArgKeys'
            elif change == 'prefix': prompt.update(selector='prompt.', selectorMatchOperator='StartsWith')
            else: prompt['exclusionManagedRuleSets'][0]['ruleGroups'] = [{'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT'}]
            with self.subTest(profile=name, change=change), self.assertRaises(ValueError):
                selected_profiles(configuration(), manifest=value)

    def test_embedding_profiles_bind_only_approved_fields_and_keep_the_portal_cookie(self):
        profiles = {p['name']: p for p in load_manifest()['profiles']}
        for name, fields, paths in (
                ('g-embeddings', set(),
                 ['/models/cohere/v1/embed', '/models/openai-embeddings/v1/embeddings']),
                ('p-embeddings', {'texts'}, ['/api/models/embeddings'])):
            profile = profiles[name]
            self.assertEqual(profile['paths'], paths)
            self.assertEqual({e['selector'] for e in profile['exclusions']}, fields)
            for entry in profile['exclusions']:
                self.assertEqual(entry, text_data_exclusion(entry['selector']))
            if name == 'p-embeddings':
                configured = desired_policy(policy(), profile, configuration())
                cookie = portal_session_exclusions()
                self.assertEqual(len(cookie), 1)
                self.assertTrue(all(e in configured['properties']['managedRules']['exclusions'] for e in cookie))

    def test_embedding_group_scope_rejects_unapproved_routes_fields_variables_and_categories(self):
        profiles = {p['name']: p for p in load_manifest()['profiles']}
        name = 'p-embeddings'
        good = {'version': 2, 'profiles': [profiles[name]]}
        selected_profiles(configuration(), manifest=good)
        for change in ('version', 'scope', 'profile', 'reduced-paths', 'extra-path', 'wildcard-path',
                       'neighbor-path', 'other-field', 'metadata', 'model', 'dimensions', 'images', 'key', 'prefix', 'protocol-group'):
            value = copy.deepcopy(good)
            profile = value['profiles'][0]
            entry = profile['exclusions'][0]
            if change == 'version': value['version'] = 1
            elif change == 'scope': profile['scope'] = 'gateway'
            elif change == 'profile': profile['name'] = 'p-rerank'
            elif change == 'reduced-paths': profile['paths'].pop()
            elif change == 'extra-path': profile['paths'].append('/unapproved/embeddings')
            elif change == 'wildcard-path': profile['paths'][0] += '/*'
            elif change == 'neighbor-path': profile['paths'][0] += '/neighbor'
            elif change == 'other-field': entry['selector'] = 'input'
            elif change in ('metadata', 'model', 'dimensions', 'images'): entry['selector'] = change
            elif change == 'key': entry['matchVariable'] = 'RequestArgKeys'
            elif change == 'prefix': entry.update(selector=entry['selector'] + '.', selectorMatchOperator='StartsWith')
            else: entry['exclusionManagedRuleSets'][0]['ruleGroups'] = [{'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT'}]
            with self.subTest(profile=name, change=change), self.assertRaises(ValueError):
                selected_profiles(configuration(), manifest=value)

    def test_ai_group_policy_uses_only_approved_fields_across_supported_profiles(self):
        current = load_manifest(ROOT / 'apps/api-gateway/waf-data-exclusions.json')
        self.assertEqual(current['version'], 2)
        profiles = {p['name']: p for p in current['profiles']}
        expected_groups = {
            'REQUEST-930-APPLICATION-ATTACK-LFI', 'REQUEST-931-APPLICATION-ATTACK-RFI',
            'REQUEST-932-APPLICATION-ATTACK-RCE', 'REQUEST-933-APPLICATION-ATTACK-PHP',
            'REQUEST-941-APPLICATION-ATTACK-XSS', 'REQUEST-942-APPLICATION-ATTACK-SQLI',
            'REQUEST-944-APPLICATION-ATTACK-JAVA',
        }
        fields = {}
        for name in profiles:
            approved = [field for field in contract_fields(name) if field['groups']]
            if approved and name not in DISABLED_GATEWAY_PROFILES:
                fields[name] = {
                    'values': {f['selector'] for f in approved if f['matchVariable'] == 'RequestArgValues'
                               and f['selectorMatchOperator'] == 'Equals'},
                    'schemas': {f['selector'] for f in approved if f['selectorMatchOperator'] == 'StartsWith'},
                    'headers': {f['selector'] for f in approved if f['matchVariable'] == 'RequestHeaderValues'},
                }
        for name, scopes in fields.items():
            profile = profiles[name]
            values = scopes['values'] | scopes.get('opaque', set()) | scopes.get('sdp', set())
            expected = {('RequestArgValues', 'Equals', selector) for selector in values}
            expected |= {('RequestHeaderValues', 'Equals', selector)
                         for selector in scopes.get('headers', set())}
            prefixes = scopes['schemas'] | scopes.get('json_data', set())
            expected |= {(variable, 'StartsWith', selector) for selector in prefixes
                         for variable in ('RequestArgValues', 'RequestArgKeys')}
            actual = set()
            for entry in profile['exclusions']:
                groups = [g for rs in entry['exclusionManagedRuleSets'] for g in rs['ruleGroups'] if 'rules' not in g]
                if groups:
                    with self.subTest(profile=name, selector=entry['selector']):
                        self.assertEqual({g['ruleGroupName'] for g in groups}, expected_groups)
                    actual.add((entry['matchVariable'], entry['selectorMatchOperator'], entry['selector']))
            self.assertEqual(actual, expected)
            configured = desired_policy(policy(), profile, configuration())['properties']
            expected_settings = policy()['properties']['policySettings']
            if name not in ('p-document-status', 'g-document-status', 'g-realtime-ticket'):
                expected_settings = ai_body_settings(expected_settings)
            self.assertEqual(configured['policySettings'], expected_settings)
            if ai_content_type_profile(profile):
                self.assertEqual(configured['customRules'][:-1], policy()['properties']['customRules'])
                self.assertEqual(configured['customRules'][-1]['name'], 'coreAiContentType')
                self.assertEqual(configured['customRules'][-1]['action'], 'Block')
                self.assertEqual(configured['managedRules']['managedRuleSets'], [{
                    'ruleSetType': 'OWASP', 'ruleSetVersion': '3.2', 'ruleGroupOverrides': [{
                        'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT',
                        'rules': [{'ruleId': '920420', 'state': 'Disabled'}]}]}])
            else:
                self.assertEqual(configured['customRules'], policy()['properties']['customRules'])
                self.assertEqual(configured['managedRules']['managedRuleSets'], policy()['properties']['managedRules']['managedRuleSets'])
        for name, profile in profiles.items():
            if name not in fields:
                self.assertFalse(any('rules' not in group for entry in profile['exclusions']
                                     for rs in entry['exclusionManagedRuleSets'] for group in rs['ruleGroups']))

    def test_text_sdp_and_opaque_profiles_use_only_approved_rule_groups(self):
        profiles = {p['name']: p for p in load_manifest()['profiles']}
        fields = {
            'p-rerank': {'documents', 'query'},
            'g-live': {'instructions', 'sdp'},
            'g-realtime': {'sdp'}, 'g-pii-rest': {'text'}, 'g-pii-mcp': {'params.arguments.text'},
            'p-generate': {'message'}, 'p-speech': {'text'}, 'p-pii-redact': {'text'},
            'p-decision': {'state', 'state.', 'questions.'},
        }
        for name, selectors in fields.items():
            profile = profiles[name]
            entries = [e for e in profile['exclusions'] if e['selector'] in selectors]
            self.assertEqual(len(entries), 5 if name.endswith('-decision') else len(selectors))
            for entry in entries:
                with self.subTest(profile=name, variable=entry['matchVariable'], selector=entry['selector']):
                    self.assertEqual(entry, text_data_exclusion(
                        entry['selector'], entry['matchVariable'], entry['selectorMatchOperator']))

        entry, = profiles['p-realtime']['exclusions']
        self.assertEqual(entry, media_data_exclusion('handle'))
        self.assertTrue(exclusion_is_covered(
            exclusion('handle', 'REQUEST-942-APPLICATION-ATTACK-SQLI', ['942430', '942440']), entry))

    def test_speech_and_document_exceptions_keep_their_limited_rule_sets(self):
        profiles = {p['name']: p for p in load_manifest()['profiles']}
        limited = {
            ('p-speech', 'input'): {
                'Known-CVEs': ['800100'],
                'REQUEST-920-PROTOCOL-ENFORCEMENT': ['920230', '920271'],
                'REQUEST-932-APPLICATION-ATTACK-RCE': ['932100', '932105', '932110', '932120', '932130', '932160'],
                'REQUEST-933-APPLICATION-ATTACK-PHP': ['933151', '933210'],
                'REQUEST-941-APPLICATION-ATTACK-XSS': ['941100', '941110', '941130', '941140', '941150', '941160', '941170', '941210', '941320', '941330', '941340'],
                'REQUEST-942-APPLICATION-ATTACK-SQLI': ['942120', '942130', '942150', '942180', '942190', '942200', '942210', '942260', '942300', '942330', '942340', '942370', '942380', '942390', '942410', '942430', '942440', '942480']},
            ('p-document-upload', 'input'): {
                'REQUEST-942-APPLICATION-ATTACK-SQLI': ['942200', '942260', '942340', '942370', '942430']},
        }
        for (name, selector), expected in limited.items():
            entry = next(e for e in profiles[name]['exclusions'] if e['selector'] == selector)
            with self.subTest(profile=name, selector=selector):
                self.assertEqual((entry['matchVariable'], entry['selectorMatchOperator']),
                                 ('RequestArgValues', 'Equals'))
                self.assertEqual({g['ruleGroupName']: [r['ruleId'] for r in g['rules']]
                                  for g in entry['exclusionManagedRuleSets'][0]['ruleGroups']}, expected)
        for profile in profiles.values():
            if profile['scope'] == 'portal':
                exclusions = desired_policy(policy(), profile, configuration())['properties']['managedRules']['exclusions']
                self.assertTrue(all(cookie in exclusions for cookie in portal_session_exclusions()))

    def test_opaque_fields_do_not_expand_to_controls_or_neighbor_routes(self):
        profiles = {p['name']: p for p in load_manifest()['profiles']}
        profile = profiles['p-realtime']
        entry, = profile['exclusions']
        selector, control = 'handle', 'model'
        good = {'version': 2, 'profiles': [{**copy.deepcopy(profile), 'exclusions': [entry]}]}
        selected_profiles(configuration(), manifest=good)
        for change in ('control', 'prefix', 'key', 'neighbor', 'scope'):
            invalid = copy.deepcopy(good)
            target = invalid['profiles'][0]
            item = target['exclusions'][0]
            if change == 'control': item['selector'] = control
            elif change == 'prefix': item.update(selector=selector + '.', selectorMatchOperator='StartsWith')
            elif change == 'key': item['matchVariable'] = 'RequestArgKeys'
            elif change == 'neighbor': target['paths'] = [p + '/neighbor' for p in target['paths']]
            else: target['scope'] = 'portal' if profile['scope'] == 'gateway' else 'gateway'
            with self.subTest(profile=profile['name'], selector=selector, change=change), self.assertRaises(ValueError):
                selected_profiles(configuration(), manifest=invalid)

    def test_decision_data_keys_and_values_share_common_sets_with_exact_state_root(self):
        profiles = {p['name']: p for p in load_manifest()['profiles']}
        name = 'p-decision'
        profile = profiles[name]
        selected = {(e['matchVariable'], e['selectorMatchOperator'], e['selector'])
                    for e in profile['exclusions']
                    if any(g['ruleGroupName'] == 'Known-CVEs' and g.get('rules') == [{'ruleId': '800100'}]
                           for rs in e['exclusionManagedRuleSets'] for g in rs['ruleGroups'])}
        with self.subTest(profile=name):
            self.assertEqual(selected, {(variable, 'StartsWith', selector)
                                        for variable in ('RequestArgValues', 'RequestArgKeys')
                                        for selector in ('questions.', 'state.')}
                             | {('RequestArgValues', 'Equals', 'state')})
            self.assertTrue(all(sum('rules' not in g for rs in e['exclusionManagedRuleSets']
                                    for g in rs['ruleGroups']) == 7 for e in profile['exclusions']))

    def test_compiled_bicep_retains_group_exclusion_objects_from_the_manifest(self):
        from tests.support.bicep_helpers import compile_bicep
        from tests.support.arm_helpers import PolicyExpression

        current = load_manifest(ROOT / 'apps/api-gateway/waf-data-exclusions.json')
        compiled = compile_bicep(str(ROOT / 'infra/modules/ingress/application-gateway.bicep'))
        expanded = PolicyExpression("[variables('dataManifest')]", compiled['variables'],
                                    functions=compiled.get('functions', [])).evaluate({})
        self.assertEqual(expanded, current)
        groups = [g for p in expanded['profiles']
                  for e in p['exclusions'] for rs in e['exclusionManagedRuleSets'] for g in rs['ruleGroups']
                  if 'rules' not in g]
        source_groups = [g for p in current['profiles'] for e in p['exclusions']
                         for rs in e['exclusionManagedRuleSets'] for g in rs['ruleGroups']
                         if 'rules' not in g]
        self.assertEqual(groups, source_groups)
        self.assertTrue(all(set(group) == {'ruleGroupName'} for group in groups))

    def test_compiled_manifest_retains_declared_protection_and_uses_one_rule_per_exact_path(self):
        from tests.support.bicep_helpers import bicep_executable
        from tests.waf.test_ssml_waf import GatewayExpression

        class CompiledExpression(GatewayExpression):
            def resolve(self, item, parameters, index=0):
                if isinstance(item, str) and item.startswith('[['):
                    return item[1:]  # ARM escapes a literal leading bracket.
                if isinstance(item, str) and item.startswith('[') and item.endswith(']'):
                    return CompiledExpression(item, self.variables).evaluate(parameters, index)
                if isinstance(item, dict): return {key: self.resolve(value, parameters, index) for key, value in item.items()}
                if isinstance(item, list): return [self.resolve(value, parameters, index) for value in item]
                return item

            def evaluate(self, parameters, index=0, tree=None, bindings=None):
                selected = self.tree if tree is None else tree
                if selected[0] == 'call' and selected[1] == 'union':
                    values = [self.evaluate(parameters, index, item, bindings) for item in selected[2]]
                    if isinstance(values[0], list):
                        result = []
                        for values_list in values:
                            for item in values_list:
                                if item not in result: result.append(item)
                        return result
                return super().evaluate(parameters, index, tree, bindings)

        sample = manifest()
        sample['profiles'].append(next(p for p in load_manifest()['profiles'] if p['name'] == 'p-generate'))
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            gateway_template = 'infra/modules/ingress/application-gateway.bicep'
            for relative in (gateway_template, 'apps/api-gateway/waf-raw-body-controls.json',
                             'apps/api-gateway/waf-json-content-controls.json', 'apps/api-gateway/waf-source-url-exclusions.json',
                             'apps/api-gateway/waf-input-contracts.json', 'apps/portal/waf-session-exclusions.json'):
                target = folder / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / relative, target)
            (folder / 'apps/api-gateway/waf-data-exclusions.json').write_text(json.dumps(sample), encoding='utf-8')
            built = subprocess.run([bicep_executable(), 'build', str(folder / gateway_template), '--stdout', '--no-restore'],
                                   env={**os.environ, 'DOTNET_BUNDLE_EXTRACT_BASE_DIR': str(folder)},
                                   capture_output=True, encoding='utf-8', timeout=60)
            self.assertEqual(built.returncode, 0, built.stderr)
            template = json.loads(built.stdout)
        variables = copy.deepcopy(template['variables'])
        parameters = {key: copy.deepcopy(item.get('defaultValue', 'fixture')) for key, item in template['parameters'].items()}
        parameters.update(resourceStem='test-fixture', wafPolicyIdentifier='abc123', location='japaneast', publishedApiPaths=[CHAT],
                          wafCustomRules=[{'name': 'retain-custom', 'priority': 1, 'action': 'Block'}],
                          wafExclusions=[{'matchVariable': 'RequestHeaderValues', 'selectorMatchOperator': 'Equals', 'selector': 'Existing'}])
        evaluate = lambda item, index=0: CompiledExpression('[true()]', variables).resolve(item, parameters, index)
        # GatewayExpression expands copy variables on demand. Keep the compiled
        # input intact so an escaped literal is never decoded and parsed twice.
        profiles = evaluate("[variables('dataProfiles')]")
        self.assertEqual(profiles[0]['paths'], [CHAT])
        resources = template['resources']
        resources = list(resources.values()) if isinstance(resources, dict) else resources
        resource = next(item for item in resources if item['type'] == 'Microsoft.Network/applicationGateways')
        properties = CompiledExpression("[true()]", variables).resolve(resource['properties'], parameters)
        mapping = next(item['properties'] for item in properties['urlPathMaps'] if item['name'] == 'pathmap-protocols')
        self.assertEqual(sum(CHAT in item['properties']['paths'] for item in mapping['pathRules']), 1)
        configured = evaluate("[variables('dataPolicyProperties')]")[0]
        self.assertEqual(configured['policySettings']['mode'], 'Prevention')
        self.assertFalse(configured['policySettings']['requestBodyCheck'])
        self.assertEqual(configured['customRules'][:-1], parameters['wafCustomRules'])
        self.assertEqual(configured['customRules'][-1]['name'], 'coreAiContentType')
        self.assertEqual(configured, desired_policy({**policy(), 'properties': {**policy()['properties'],
            'policySettings': {**configured['policySettings'], 'requestBodyCheck': True}, 'customRules': parameters['wafCustomRules'],
            'managedRules': {'managedRuleSets': configured['managedRules']['managedRuleSets'],
                             'exclusions': parameters['wafExclusions']}}}, profiles[0], configuration())['properties'])

    def test_main_finite_paths_match_python_including_deployments_and_generated_mcp(self):
        from tests.support.arm_helpers import PolicyExpression
        from tests.support.bicep_helpers import compile_bicep
        from catalog.standard_apis import infrastructure_api_definitions

        template = compile_bicep('infra/main.bicep')
        expression = template['variables']['gatewayPlan']['publishedApiPaths']
        config = {'apiDefinitions': [], 'infrastructureApiDefinitions': infrastructure_api_definitions([])}
        actual = PolicyExpression(expression, template['variables']).evaluate({'configuration': config})
        self.assertEqual(set(actual), published_paths({'apiDefinitions': []}))
        self.assertIn('/tools/pii-v1-mcp/mcp', actual)
        self.assertFalse(any('{' in value for value in actual))


if __name__ == '__main__':
    unittest.main()
