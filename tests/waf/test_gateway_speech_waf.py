"""SpeechのSSML/WAVだけを通し、他のWAF保護・経路・並行変更の検出を維持する。"""
import copy
import json
import re
import unittest
from urllib.parse import unquote

from tests.waf.test_gateway_callback_waf import (
    CONFIG, GATEWAY_ID, BASE_ID, POLICY_ID as CALLBACK_POLICY_ID, gateway, policy, api_mapping,
    ready_gateway, _callback_gateway, _writable, _writable_policy,
)
from gateway_ingress import (
    SPEECH_RULE_NAME, configure_gateway_speech_waf, speech_content_type_paths, _path_gateway, _speech_policy, _raw_body_policy,
)
from tests.support.app_gateway_fixtures import AppGatewayTransport
from deployment.helpers.waf_names import policy_id, policy_name
from deployment.helpers.waf_body import ai_body_settings
from tests import REPOSITORY

ROOT = REPOSITORY
POLICY_ID = policy_id(CONFIG, 'g-speech')
PATHS = ['/models/azure-speech/v1/recognize', '/models/azure-speech/v1/synthesize']


def configuration():
    """実配備と同じAPI定義を使い、環境の識別子は合成値にする。"""
    return {**copy.deepcopy(CONFIG), 'apiDefinitions': [json.loads(
        (ROOT / 'apps/api-gateway/apis/azure-speech-v1.json').read_text(encoding='utf-8'))]}


def desired_gateway(source):
    return ready_gateway(_path_gateway(configuration(), source, GATEWAY_ID, POLICY_ID, paths=PATHS,
                                       rule_name=SPEECH_RULE_NAME, policy_key='g-speech'))


def ready_policy(desired):
    value = copy.deepcopy(desired)
    value.update({'id': POLICY_ID, 'name': policy_name(CONFIG, 'g-speech'), 'etag': '"speech-v2"',
                  'type': 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies'})
    value['properties']['provisioningState'] = 'Succeeded'
    return value


class GatewaySpeechWafTests(unittest.TestCase):
    def test_paths_come_only_from_canonical_post_contract_and_follow_exact_prefix(self):
        config = configuration()
        self.assertEqual(speech_content_type_paths(config), PATHS)
        config['apiDefinitions'][0]['path'] = 'tools/speech/v2'
        self.assertEqual(speech_content_type_paths(config), ['/tools/speech/v2/recognize', '/tools/speech/v2/synthesize'])
        config['apiDefinitions'][0]['name'] = 'unrelated-api'
        self.assertEqual(speech_content_type_paths(config), [])

    def test_speech_paths_must_be_dedicated_even_with_an_independent_prefix(self):
        config = configuration()
        api = config['apiDefinitions'][0]
        api['path'] = 'tools/speech/v2'
        api['operations'].append({'name': 'read-status', 'method': 'GET', 'urlTemplate': '/Synthesize'})
        with self.assertRaisesRegex(ValueError, 'shared by multiple operations'):
            speech_content_type_paths(config)

    def test_wildcards_parameter_paths_mime_and_method_drift_are_rejected(self):
        for field, value in [('path', 'models/speech/*'), ('path', 'models/{speech}'), ('path', 'models/../speech'),
                             ('method', 'GET'), ('route', '/synthesize/*'), ('mime', ['text/xml']), ('format', 'json')]:
            config = configuration()
            api = config['apiDefinitions'][0]
            operation = next(item for item in api['operations'] if item['name'] == 'tts')
            if field == 'path': api['path'] = value
            elif field == 'method': operation['method'] = value
            elif field == 'route': operation['urlTemplate'] = value
            else: api['authorization']['operationConstraints']['tts']['contentTypes' if field == 'mime' else 'bodyFormat'] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                speech_content_type_paths(config)

    def test_policy_disables_body_check_and_only_920420_and_retains_all_common_protection(self):
        base = policy()
        before = copy.deepcopy(base)
        desired = _speech_policy(base)
        overrides = desired['properties']['managedRules']['managedRuleSets'][0].pop('ruleGroupOverrides')
        expected = _writable_policy(base)
        expected['properties']['managedRules']['managedRuleSets'][0].pop('ruleGroupOverrides')
        expected['properties']['policySettings'] = ai_body_settings(base['properties']['policySettings'], 'g-speech')
        self.assertEqual(desired['properties']['policySettings']['mode'], 'Prevention')
        self.assertFalse(desired['properties']['policySettings']['requestBodyCheck'])
        self.assertEqual(desired, expected)
        self.assertEqual(base, before)
        self.assertEqual(overrides, [{'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT',
                                     'rules': [{'ruleId': '920420', 'state': 'Disabled'}]}])

    def test_existing_overrides_survive_and_920470_cannot_be_disabled(self):
        base = policy()
        rules = [{'ruleId': '920470', 'state': 'Enabled'}, {'ruleId': '920420', 'state': 'Enabled'}]
        base['properties']['managedRules']['managedRuleSets'][0]['ruleGroupOverrides'] = [
            {'ruleGroupName': 'REQUEST-920-PROTOCOL-ENFORCEMENT', 'rules': rules},
            {'ruleGroupName': 'REQUEST-942-APPLICATION-ATTACK-SQLI', 'rules': [{'ruleId': '942100', 'state': 'Enabled'}]}]
        desired = _speech_policy(base)
        actual = desired['properties']['managedRules']['managedRuleSets'][0]['ruleGroupOverrides']
        self.assertEqual(actual[0]['rules'], [{'ruleId': '920470', 'state': 'Enabled'}, {'ruleId': '920420', 'state': 'Disabled'}])
        self.assertEqual(actual[1], base['properties']['managedRules']['managedRuleSets'][0]['ruleGroupOverrides'][1])
        rules[0]['state'] = 'Disabled'
        with self.assertRaisesRegex(ValueError, '920470'):
            _speech_policy(base)

    def test_existing_callback_portal_routes_and_l7_rewrite_are_preserved(self):
        source = ready_gateway(_callback_gateway(CONFIG, gateway(path_based=True), GATEWAY_ID, CALLBACK_POLICY_ID))
        original = copy.deepcopy(source)
        desired = desired_gateway(source)
        speech = api_mapping(desired)['pathRules'][0]
        self.assertEqual(speech['name'], SPEECH_RULE_NAME)
        self.assertEqual(speech['properties']['paths'], PATHS)
        self.assertEqual(speech['properties']['firewallPolicy'], {'id': POLICY_ID})
        self.assertEqual(api_mapping(desired)['pathRules'][1:], api_mapping(source)['pathRules'])
        self.assertEqual(desired['properties']['urlPathMaps'][0], source['properties']['urlPathMaps'][0])
        for key in ('rewriteRuleSets', 'httpListeners', 'backendHttpSettingsCollection', 'backendAddressPools'):
            self.assertEqual(desired['properties'][key], source['properties'][key])
        self.assertEqual(source, original)

    def test_reuses_policy_and_route_names_and_second_run_does_not_write(self):
        source, base = gateway(path_based=True), policy()
        updated_gateway, updated_policy = desired_gateway(source), ready_policy(_speech_policy(base))
        transport = AppGatewayTransport([{'statusCode': 200, 'body': source}, {'statusCode': 200, 'body': base},
            {'statusCode': 404}, {'statusCode': 202}, {'statusCode': 200, 'body': updated_policy},
            {'statusCode': 202}, {'statusCode': 200, 'body': updated_gateway}])
        receipt = configure_gateway_speech_waf(configuration(), transport, sleep=lambda _: None)
        self.assertEqual(receipt['policyId'], POLICY_ID)
        self.assertEqual(receipt['disabledRuleIds'], ['920420'])
        self.assertEqual(receipt['retainedRuleIds'], ['920470', '930100', '930110'])
        self.assertFalse(receipt['requestBodyCheck'])
        self.assertFalse(receipt['rawBodyTraversalAdjustment'])
        writes = [call for call in transport.calls if call['method'] == 'PUT']
        self.assertEqual(writes[0]['headers'], {'If-None-Match': '*'})
        self.assertEqual(writes[1]['headers'], {'If-Match': '"gateway-v1"'})
        again = AppGatewayTransport([{'statusCode': 200, 'body': updated_gateway}, {'statusCode': 200, 'body': base},
                           {'statusCode': 200, 'body': updated_policy}])
        receipt = configure_gateway_speech_waf(configuration(), again)
        self.assertFalse(receipt['policyUpdated'])
        self.assertFalse(receipt['gatewayUpdated'])
        self.assertEqual([call['method'] for call in again.calls], ['GET', 'GET', 'GET'])

    def test_owned_speech_waf_updates_without_gateway_write_and_restores_traversal_checks(self):
        source, base = desired_gateway(gateway(path_based=True)), policy()
        existing = ready_policy(_raw_body_policy(base))
        existing['properties']['pathBasedRules'] = [
            {'id': GATEWAY_ID + '/urlPathMaps/pathmap-protocols/pathRules/' + SPEECH_RULE_NAME}]
        expected = _speech_policy(base)
        transport = AppGatewayTransport([{'statusCode': 200, 'body': source}, {'statusCode': 200, 'body': base},
            {'statusCode': 200, 'body': existing}, {'statusCode': 202},
            {'statusCode': 200, 'body': ready_policy(expected)}])
        receipt = configure_gateway_speech_waf(configuration(), transport)
        self.assertTrue(receipt['policyUpdated'])
        self.assertFalse(receipt['gatewayUpdated'])
        writes = [call for call in transport.calls if call['method'] == 'PUT']
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]['headers'], {'If-Match': existing['etag']})
        self.assertEqual(writes[0]['body'], expected)

    def test_shared_speech_policy_or_unknown_protection_stops_before_writes(self):
        for case in ('path', 'other-map', 'listener', 'backlink', 'custom', 'settings', 'managed'):
            source, base = desired_gateway(gateway(path_based=True)), policy()
            current = ready_policy(_raw_body_policy(base))
            props = current['properties']
            if case == 'path':
                api_mapping(source)['pathRules'][1]['properties']['firewallPolicy'] = {'id': POLICY_ID}
            elif case == 'other-map':
                source['properties']['urlPathMaps'][0]['properties']['pathRules'][0]['properties']['firewallPolicy'] = {'id': POLICY_ID}
            elif case == 'listener':
                source['properties']['httpListeners'].append({'name': 'other', 'properties': {'firewallPolicy': {'id': POLICY_ID}}})
            elif case == 'backlink':
                props['pathBasedRules'] = [{'id': GATEWAY_ID + '/urlPathMaps/other/pathRules/other'}]
            elif case == 'custom':
                props['customRules'].append({'name': 'extra', 'action': 'Block'})
            elif case == 'settings':
                props['policySettings']['logScrubbing']['state'] = 'Disabled'
            else:
                props['managedRules']['exclusions'].append({'selector': 'unknown'})
            transport = AppGatewayTransport([{'statusCode': 200, 'body': value} for value in (source, base, current)])
            with self.subTest(case=case), self.assertRaises(ValueError):
                configure_gateway_speech_waf(configuration(), transport)
            self.assertTrue(all(call['method'] == 'GET' for call in transport.calls))

    def test_speech_requires_common_traversal_rules_and_prevention(self):
        for change in ('930100', '930110', 'mode', 'requestBodyCheck'):
            base = policy()
            if change in ('930100', '930110'):
                base['properties']['managedRules']['managedRuleSets'][0]['ruleGroupOverrides'] = [{
                    'ruleGroupName': 'REQUEST-930-APPLICATION-ATTACK-LFI',
                    'rules': [{'ruleId': change, 'state': 'Disabled'}]}]
            else:
                base['properties']['policySettings'][change] = 'Detection' if change == 'mode' else False
            with self.subTest(change=change), self.assertRaises(ValueError):
                _speech_policy(base)

    def test_azure_reordered_paths_finish_routing_poll_and_repeated_run_is_readonly(self):
        source, base = desired_gateway(gateway(path_based=True)), policy()
        mapping = api_mapping(source)
        # The managed rule stays between unrelated rules; only its policy needs updating.
        selected = mapping['pathRules'].pop(0)
        mapping['pathRules'].append(selected)
        following = copy.deepcopy(mapping['pathRules'][0])
        following['name'] = 'following-api'
        following['properties']['paths'] = ['/unrelated/exact']
        mapping['pathRules'].append(following)
        selected['properties']['firewallPolicy'] = {'id': BASE_ID}
        before = copy.deepcopy(source)
        observed = desired_gateway(source)
        observed_rule = next(rule for rule in api_mapping(observed)['pathRules']
                             if rule['name'] == SPEECH_RULE_NAME)
        observed_rule['properties']['paths'].reverse()
        updated_policy = ready_policy(_speech_policy(base))
        transport = AppGatewayTransport([{'statusCode': 200, 'body': source}, {'statusCode': 200, 'body': base},
            {'statusCode': 200, 'body': updated_policy}, {'statusCode': 202},
            {'statusCode': 200, 'body': observed}])
        receipt = configure_gateway_speech_waf(configuration(), transport, timeout=1,
            sleep=lambda _: self.fail('Succeeded routing with the same paths must finish polling'))
        self.assertTrue(receipt['gatewayUpdated'])
        self.assertFalse(receipt['policyUpdated'])
        self.assertEqual(source, before)
        writes = [call for call in transport.calls if call['method'] == 'PUT']
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]['headers'], {'If-Match': '"gateway-v2"'})
        sent = writes[0]['body']
        self.assertEqual([rule['name'] for rule in api_mapping(sent)['pathRules']],
                         [rule['name'] for rule in mapping['pathRules']])
        self.assertEqual(api_mapping(sent)['pathRules'][0], mapping['pathRules'][0])
        self.assertEqual(api_mapping(sent)['pathRules'][2], mapping['pathRules'][2])
        self.assertEqual(sent['properties']['rewriteRuleSets'], source['properties']['rewriteRuleSets'])
        self.assertEqual(api_mapping(sent)['defaultRewriteRuleSet'], mapping['defaultRewriteRuleSet'])
        self.assertEqual(api_mapping(sent)['pathRules'][1]['properties']['rewriteRuleSet'],
                         selected['properties']['rewriteRuleSet'])
        again = AppGatewayTransport([{'statusCode': 200, 'body': observed}, {'statusCode': 200, 'body': base},
                           {'statusCode': 200, 'body': updated_policy}])
        receipt = configure_gateway_speech_waf(configuration(), again)
        self.assertFalse(receipt['policyUpdated'])
        self.assertFalse(receipt['gatewayUpdated'])
        self.assertEqual([call['method'] for call in again.calls], ['GET', 'GET', 'GET'])
        self.assertEqual(observed_rule['properties']['paths'], list(reversed(PATHS)))

    def test_existing_exact_rule_rejects_path_or_backend_drift(self):
        for case in ('missing-path', 'extra-path', 'duplicate-path', 'pool', 'settings', 'rewrite'):
            source = desired_gateway(gateway(path_based=True))
            current = api_mapping(source)['pathRules'][0]['properties']
            current['paths'].reverse()
            if case == 'missing-path':
                current['paths'].pop()
            elif case == 'extra-path':
                current['paths'].append('/unrelated/extra')
            elif case == 'duplicate-path':
                current['paths'].append(current['paths'][0])
            else:
                key = {'pool': 'backendAddressPool', 'settings': 'backendHttpSettings',
                       'rewrite': 'rewriteRuleSet'}[case]
                current[key] = {'id': '/other/' + case}
            before = copy.deepcopy(source)
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, 'backend, rewrite or path'):
                _path_gateway(configuration(), source, GATEWAY_ID, POLICY_ID,
                    paths=PATHS, rule_name=SPEECH_RULE_NAME, policy_key='g-speech')
            self.assertEqual(source, before)

    def test_reordered_managed_paths_still_move_above_a_matching_wildcard(self):
        source = desired_gateway(gateway(path_based=True))
        mapping = api_mapping(source)
        selected = mapping['pathRules'].pop(0)
        selected['properties']['paths'].reverse()
        mapping['pathRules'][0]['properties']['paths'] = ['/models/*']
        mapping['pathRules'].append(selected)
        before = copy.deepcopy(source)
        result = _path_gateway(configuration(), source, GATEWAY_ID, POLICY_ID,
            paths=PATHS, rule_name=SPEECH_RULE_NAME, policy_key='g-speech')
        rules = api_mapping(result)['pathRules']
        self.assertEqual([rule['name'] for rule in rules], [SPEECH_RULE_NAME, 'existing-api'])
        self.assertEqual(rules[0]['properties']['paths'], list(reversed(PATHS)))
        self.assertEqual(rules[1], mapping['pathRules'][0])
        self.assertEqual(result['properties']['rewriteRuleSets'], source['properties']['rewriteRuleSets'])
        self.assertEqual(source, before)

    def test_arm_empty_skipped_rule_sets_finish_policy_polling_and_second_run_is_readonly(self):
        source, base = desired_gateway(gateway(path_based=True)), policy()
        for rule in base['properties']['customRules']:
            rule['skippedManagedRuleSets'] = []
        observed = ready_policy(_speech_policy(base))
        for rule in observed['properties']['customRules']:
            rule['skippedManagedRuleSets'] = []
        transport = AppGatewayTransport([{'statusCode': 200, 'body': source}, {'statusCode': 200, 'body': base},
            {'statusCode': 404}, {'statusCode': 202}, {'statusCode': 200, 'body': observed}])
        receipt = configure_gateway_speech_waf(configuration(), transport, timeout=1, sleep=lambda _: None)
        self.assertTrue(receipt['policyUpdated'])
        self.assertFalse(receipt['gatewayUpdated'])
        self.assertEqual(len([call for call in transport.calls if call['method'] == 'PUT']), 1)
        again = AppGatewayTransport([{'statusCode': 200, 'body': source}, {'statusCode': 200, 'body': base},
                           {'statusCode': 200, 'body': observed}])
        receipt = configure_gateway_speech_waf(configuration(), again)
        self.assertFalse(receipt['policyUpdated'])
        self.assertFalse(receipt['gatewayUpdated'])
        self.assertTrue(all(call['method'] == 'GET' for call in again.calls))

    def test_policy_normalization_preserves_nonempty_skips_and_unknown_custom_rule_fields(self):
        base = policy()
        custom = base['properties']['customRules'][0]
        custom['skippedManagedRuleSets'] = [{'ruleSetType': 'OWASP', 'ruleSetVersion': '3.2'}]
        custom['futureProtection'] = {'keep': True}
        before = copy.deepcopy(base)
        self.assertEqual(_writable_policy(base)['properties']['customRules'], before['properties']['customRules'])
        self.assertEqual(base, before)
        for unknown in (None, '', {'future': True}):
            custom['skippedManagedRuleSets'] = unknown
            self.assertEqual(_writable_policy(base)['properties']['customRules'][0]['skippedManagedRuleSets'], unknown)
        custom['skippedManagedRuleSets'] = []
        normalized = _writable_policy(base)['properties']['customRules'][0]
        self.assertNotIn('skippedManagedRuleSets', normalized)
        self.assertEqual(normalized['futureProtection'], {'keep': True})

    def test_external_waf_is_rejected_and_no_speech_api_requires_no_azure_read(self):
        source = gateway()
        source['properties']['firewallPolicy']['id'] = '/enterprise/waf'
        transport = AppGatewayTransport([{'statusCode': 200, 'body': source}])
        with self.assertRaisesRegex(ValueError, 'external WAF'):
            configure_gateway_speech_waf(configuration(), transport)
        self.assertEqual([call['method'] for call in transport.calls], ['GET'])
        empty = AppGatewayTransport([])
        self.assertFalse(configure_gateway_speech_waf(CONFIG, empty)['required'])
        self.assertEqual(empty.calls, [])

    def test_raw_body_adjustment_separates_inspection_and_keeps_four_non_body_block_controls(self):
        base = policy()
        configured = _raw_body_policy(base)['properties']
        self.assertEqual(base, policy())
        self.assertEqual(configured['policySettings'], ai_body_settings(base['properties']['policySettings']))
        rules = configured['customRules']
        self.assertEqual(rules[0], base['properties']['customRules'][0])
        self.assertEqual([rule['priority'] for rule in rules[1:]], [2, 3, 4, 5])
        self.assertEqual({rule['matchConditions'][0]['matchVariables'][0]['variableName'] for rule in rules[1:]},
                         {'RequestUri', 'QueryString', 'RequestHeaders', 'RequestCookies'})
        for rule in rules[1:]:
            self.assertEqual(rule['action'], 'Block')
            condition = rule['matchConditions'][0]
            self.assertEqual(len(condition['matchVariables']), 1)
            self.assertNotIn('selector', condition['matchVariables'][0])
            expression = re.compile(condition['matchValues'][0])
            for value in ('../file', r'..\file', '/dir/..', 'q=../file', '%2e%2e%2ffile', '%252e%252e%252ffile', '%25252e%25252e%25252ffile', '.%00./file'):
                self.assertIsNotNone(expression.search(unquote(value).replace('\x00', '').lower()), value)
            for depth in range(9):
                dot, slash = '%' + '25' * depth + '2e', '%' + '25' * depth + '5c'
                self.assertIsNotNone(expression.search(unquote(dot + dot + slash).lower()))
            self.assertIsNone(expression.search('normal/file.txt?key=value'))
        groups = configured['managedRules']['managedRuleSets'][0]['ruleGroupOverrides']
        self.assertEqual(groups[-1], {'ruleGroupName': 'REQUEST-930-APPLICATION-ATTACK-LFI',
                                     'rules': [{'ruleId': '930110', 'state': 'Disabled'}]})

    def test_raw_custom_rule_collisions_disabled_930100_and_detection_mode_are_rejected(self):
        for mutation in ('name', 'priorities', '930100', 'mode'):
            base = policy()
            if mutation == 'name': base['properties']['customRules'][0]['name'] = 'coreRawTraversalUri'
            elif mutation == 'priorities': base['properties']['customRules'] = [
                {'name': 'existing-' + str(priority), 'priority': priority, 'action': 'Block'} for priority in range(1, 101)]
            elif mutation == 'mode': base['properties']['policySettings']['mode'] = 'Detection'
            else: base['properties']['managedRules']['managedRuleSets'][0]['ruleGroupOverrides'] = [{
                'ruleGroupName': 'REQUEST-930-APPLICATION-ATTACK-LFI', 'rules': [{'ruleId': '930100', 'state': 'Disabled'}]}]
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                _raw_body_policy(base)

    def test_existing_speech_rule_does_not_move_or_require_a_gateway_put(self):
        source = desired_gateway(gateway(path_based=True))
        mapping = api_mapping(source)
        mapping['pathRules'].append(mapping['pathRules'].pop(0))
        result = _path_gateway(configuration(), source, GATEWAY_ID, POLICY_ID,
            paths=PATHS, rule_name=SPEECH_RULE_NAME, policy_key='g-speech')
        self.assertEqual(result, _writable(source))

    def test_other_path_owners_and_noncanonical_speech_shapes_are_rejected_without_migration(self):
        for mutation in ('owner', 'extra-path', 'policy'):
            source = desired_gateway(gateway(path_based=True))
            rule = api_mapping(source)['pathRules'][0]
            if mutation == 'owner': rule['name'] = 'another-purpose'
            elif mutation == 'extra-path': rule['properties']['paths'].append('/company/ssml')
            else: rule['properties']['firewallPolicy'] = {'id': policy_id(CONFIG, 'g-images')}
            before = copy.deepcopy(source)
            transport = AppGatewayTransport([{'statusCode': 200, 'body': source}])
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                configure_gateway_speech_waf(configuration(), transport)
            self.assertEqual(source, before)
            self.assertEqual([call['method'] for call in transport.calls], ['GET'])

    def test_bicep_matches_speech_helper_and_has_one_canonical_speech_policy(self):
        from tests.waf.test_gateway_document_waf import GatewayDocumentWafBicepTests
        GatewayDocumentWafBicepTests.setUpClass()
        helper = GatewayDocumentWafBicepTests()
        values = helper.parameters(documentUploadPaths=[], speechRawBodyPaths=PATHS)
        baseline = helper.value(helper.resource("g-base")['properties'], values)
        resource = helper.resource("g-speech")
        self.assertTrue(helper.value(resource['condition'], values))
        self.assertEqual(helper.value(resource['properties'], values), _speech_policy({'properties': baseline})['properties'])
        gateway_resource = next(item for item in helper.resources if item['type'] == 'Microsoft.Network/applicationGateways')
        properties = helper.value(gateway_resource['properties'], values)
        mapping = next(item['properties'] for item in properties['urlPathMaps'] if item['name'] == 'pathmap-protocols')
        selected = [item for item in mapping['pathRules'] if item['name'] == SPEECH_RULE_NAME]
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]['properties']['paths'], PATHS)
        self.assertTrue(selected[0]['properties']['firewallPolicy']['id'].endswith('/wafpol-g-speech-abc123'))
        self.assertEqual(sum(path in rule['properties']['paths'] for rule in mapping['pathRules'] for path in PATHS), 2)
        disabled = helper.parameters(documentUploadPaths=[], speechRawBodyPaths=[])
        self.assertFalse(helper.value(resource['condition'], disabled))

    def test_raw_controls_have_no_ineffective_ssml_body_rule_and_fit_four_free_priorities(self):
        base = policy()
        controls = _raw_body_policy(base)['properties']['customRules']
        self.assertEqual(len(controls), len(base['properties']['customRules']) + 4)
        self.assertEqual([rule['name'] for rule in controls[-4:]], ['coreRawTraversalUri', 'coreRawTraversalQuery', 'coreRawTraversalHeaders', 'coreRawTraversalCookies'])
        self.assertNotIn('RequestBody', json.dumps(controls[-4:]))
        base['properties']['customRules'] = [{'name': 'existing-' + str(priority), 'priority': priority, 'action': 'Block'} for priority in range(1, 97)]
        self.assertEqual(len(_raw_body_policy(base)['properties']['customRules']), 100)
        base['properties']['customRules'].append({'name': 'last-slot', 'priority': 97, 'action': 'Block'})
        with self.assertRaisesRegex(ValueError, 'priorities'):
            _raw_body_policy(base)


if __name__ == '__main__':
    unittest.main()
