"""Reviewed wire types and model-independent WAF rendering."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock
from tests import REPOSITORY

ROOT = REPOSITORY
from validation.waf_contracts import (APP_GROUPS, CATALOG, MANIFEST, approved_group_scopes,
                           contract_fields, contract_inventory,
                           generated_manifest, load_contracts, render, require_source_routes)



class WireContractTests(unittest.TestCase):
    def tree(self, folder):
        root = Path(folder)
        for name in (CATALOG, MANIFEST, 'apps/api-gateway/public-bindings.json', 'apps/foundry/model-capabilities.json'):
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, target)
        source = ROOT / 'apps/api-gateway/apis'
        shutil.copytree(source, root / 'apps/api-gateway/apis')
        return root

    def test_static_bicep_asset_is_the_exact_deterministic_rendering(self):
        self.assertEqual(render(check=True), generated_manifest())

    def test_codex_catalog_has_no_body_or_exclusion_profile(self):
        rows = [r for r in contract_inventory() if r['operation'] == 'codex-models']
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row['api'], row['method'], row['urlTemplate'], row['transport']),
                         ('openai-inference-v1', 'GET', '/codex/models', 'http'))
        self.assertIsNone(row['model'])
        self.assertEqual(row['bodyFormat'], 'none')
        self.assertEqual(row['profiles'], [])
        self.assertTrue(row['waf_applicable'])

    def test_canonical_media_type_is_reused_at_message_and_tool_result_positions(self):
        catalog = load_contracts()
        content = catalog['types']['response-content']['variants']
        self.assertIn({'ref': 'response-media'}, content)
        item = catalog['types']['response-item']['properties']
        for name in ('content', 'output'):
            self.assertIn({'kind': 'array', 'items': {'ref': 'response-content'}}, item[name]['variants'])
        fields = contract_fields('g-responses')
        media = {f['selector']: f for f in fields if f['groups']}
        for parent in ('input.content', 'input.output'):
            for leaf in ('image_url', 'audio_url', 'file_data', 'encrypted_content'):
                self.assertEqual(set(media[parent + '.' + leaf]['groups']), APP_GROUPS)

    def test_native_opaque_variants_and_image_generation_history_are_classified(self):
        fields = {f['selector']: f for f in contract_fields('g-responses') if f['groups']}
        expected = {'input.encrypted_content': 'opaque', 'input.encrypted_function_args': 'opaque',
                    'input.result': 'opaque', 'input.revised_prompt': 'text',
                    'tools.input_image_mask.image_url': 'media-url'}
        for name, kind in expected.items():
            self.assertEqual(fields[name]['data_type'], kind)
            self.assertEqual(set(fields[name]['groups']), APP_GROUPS)

    def test_flux_routes_bind_each_catalog_operation_to_the_image_contract(self):
        rows = [row for row in contract_inventory() if row['api'] == 'blackforest-images-v1']
        self.assertEqual(len(rows), 4)
        self.assertEqual(
            {(row['operation'], row['model'], row['urlTemplate'], tuple(row['profiles'])) for row in rows},
            {(f'flux2-{variant}-{action}', f'FLUX.2-{variant}', f'/flux-2-{variant}/{suffix}', ('g-images',))
             for variant in ('flex', 'pro') for action, suffix in (('generate', 'generations'), ('edit', 'edits'))})

    def test_all_confirmed_flux_slots_share_one_opaque_type(self):
        fields = {f['selector']: f for f in contract_fields('g-images') if f['groups']}
        for i in range(1, 9):
            name = 'input_image' if i == 1 else 'input_image_' + str(i)
            self.assertEqual(fields[name]['data_type'], 'opaque')
            self.assertEqual(set(fields[name]['groups']), APP_GROUPS)
        self.assertNotIn('input_image_9', fields)
        self.assertNotIn('input_image_10', fields)
        profile = next(p for p in load_contracts()['profiles'] if p['name'] == 'g-images')
        self.assertIn('wire-name-unconfirmed', profile['unverified'][0]['status'])

    def test_model_content_urls_receive_finite_app_groups_but_control_urls_do_not(self):
        for profile, name in [('g-responses', 'input.content.image_url'),
                              ('g-chat-completions', 'messages.content.image_url.url')]:
            field = next(f for f in contract_fields(profile) if f['selector'] == name)
            self.assertEqual(set(field['groups']), APP_GROUPS)
        field = next(f for f in contract_fields('g-responses') if f['selector'] == 'input.content.file_url')
        self.assertEqual(field['data_type'], 'control')
        self.assertEqual(field['groups'], [])

    def test_semantic_types_never_disable_protocol_cve_or_aggregate_groups(self):
        for profile in generated_manifest()['profiles']:
            for entry in profile['exclusions']:
                for group in entry['exclusionManagedRuleSets'][0]['ruleGroups']:
                    if 'rules' not in group:
                        self.assertIn(group['ruleGroupName'], APP_GROUPS)
                    else:
                        self.assertFalse({'949110', '980130'} & {r['ruleId'] for r in group['rules']})

    def test_catalog_rejects_unreviewed_common_protocol_rules_and_whole_protocol_group(self):
        for change in ('rule', 'group'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                root = self.tree(folder)
                value = load_contracts(root)
                if change == 'rule':
                    value['groupSetRuleExclusions']['ai-data'][
                        'REQUEST-921-PROTOCOL-ATTACK'].append('921120')
                else:
                    value['groupSets']['ai-data'].append('REQUEST-921-PROTOCOL-ATTACK')
                (root / CATALOG).write_text(json.dumps(value))
                with self.assertRaises(ValueError):
                    generated_manifest(root)

    def test_control_envelopes_have_only_field_specific_exceptions(self):
        for profile in ('p-document-upload', 'p-speech'):
            field = next(f for f in contract_fields(profile) if f['selector'] == 'input')
            self.assertEqual(field['data_type'], 'control')
            self.assertEqual(field['groups'], [])
        self.assertFalse(any(f['groups'] for f in contract_fields('g-responses')
                             if f['selector'] in ('model', 'input.id', 'input.operation.path')))

    def test_no_broad_parent_wildcard_is_generated(self):
        forbidden = {'input.', 'messages.', 'tools.', 'metadata.', '*'}
        for profile in generated_manifest()['profiles']:
            self.assertFalse(forbidden & {e['selector'] for e in profile['exclusions']})

    def test_response_call_id_stays_control_without_argument_exclusions(self):
        field = next(f for f in contract_fields('g-responses') if f['selector'] == 'input.call_id')
        self.assertEqual(field['data_type'], 'control')
        self.assertEqual(field['groups'], [])
        opaque = next(f for f in contract_fields('g-responses') if f['selector'] == 'input.encrypted_content')
        self.assertEqual(opaque['data_type'], 'opaque')
        self.assertEqual(set(opaque['groups']), APP_GROUPS)
        selected = [(p['name'], p['paths'], e) for p in generated_manifest()['profiles']
                    for e in p['exclusions'] if e['selector'].startswith('input.call_id')]
        self.assertEqual(selected, [])
        self.assertNotIn(('RequestArgValues', 'Equals', 'input.call_id'),
                         approved_group_scopes()['g-responses']['fields'])

    def test_unknown_leaf_and_reference_cycle_stop_rendering(self):
        for mutation in ('unclassified', 'cycle'):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as folder:
                root = self.tree(folder)
                catalog = load_contracts(root)
                catalog['types']['response-content'] = (
                    {'kind': 'leaf'} if mutation == 'unclassified' else {'ref': 'response-content'})
                (root / CATALOG).write_text(json.dumps(catalog))
                with self.assertRaises(ValueError):
                    generated_manifest(root)

    def test_new_published_operation_requires_input_contract_review(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.tree(folder)
            path = root / 'apps/api-gateway/apis/openai-images-v1.json'
            value = json.loads(path.read_text(encoding='utf-8'))
            value['operations'].append({'name': 'future-operation', 'method': 'POST', 'urlTemplate': '/future'})
            path.write_text(json.dumps(value), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'Unreviewed published operation'):
                contract_inventory(root)

    def test_model_add_remove_changes_inventory_without_changing_model_waf_patterns(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.tree(folder)
            path = root / 'apps/foundry/model-capabilities.json'
            value = json.loads(path.read_text(encoding='utf-8'))
            catalog = value['operationModels']['openai-images-v1']
            old_models = catalog['image-edit']
            catalog['image-edit'] = ['synthetic-image-model']
            path.write_text(json.dumps(value), encoding='utf-8')
            expected = '/models/openai-images/v1/deployments/*'
            profile = next(p for p in generated_manifest(root)['profiles'] if p['name'] == 'g-images')
            self.assertIn(expected, profile['paths'])
            self.assertTrue(all('/deployments/' + model + '/edits' not in '\n'.join(profile['paths']) for model in old_models))
            self.assertTrue(any(row['model'] == 'synthetic-image-model' for row in contract_inventory(root)))
            self.assertEqual(render(root, check=True), generated_manifest(root))
            render(root)
            render(root, check=True)

    def test_normal_update_routes_use_the_canonical_model_prefix_independently_of_model_list(self):
        from operations.waf_policy import selected_profiles
        from catalog.standard_apis import infrastructure_api_definitions
        from deployment.helpers.waf_body import managed_ai_paths
        apis = infrastructure_api_definitions([])
        api = next(a for a in apis if a['name'] == 'openai-images-v1')
        selected = api['authorization']['operationConstraints']['image-edit']['allowedModels'][0]
        api['authorization']['operationConstraints']['image-edit']['allowedModels'] = [selected]
        config = {'apiDefinitions': apis}
        expected = '/models/openai-images/v1/deployments/*'
        result = next(p for p in selected_profiles(config) if p['name'] == 'g-images')
        self.assertIn(expected, result['paths'])
        self.assertIn(expected, managed_ai_paths(config))
        api['name'] = 'custom-api'
        with self.assertRaisesRegex(ValueError, 'changed API input contract'):
            selected_profiles(config)
        with self.assertRaises(ValueError):
            managed_ai_paths(config)

    def test_parameter_only_new_model_keeps_static_bicep_and_python_on_the_same_prefix(self):
        from catalog.standard_apis import infrastructure_api_definitions
        from deployment.helpers.waf_body import managed_ai_paths
        apis = infrastructure_api_definitions([])
        api = next(a for a in apis if a['name'] == 'openai-images-v1')
        api['authorization']['operationConstraints']['image-edit']['allowedModels'] = ['synthetic-image-model']
        selected = require_source_routes(apis)
        profile = next(p for p in selected['profiles'] if p['name'] == 'g-images')
        self.assertIn('/models/openai-images/v1/deployments/*', profile['paths'])
        self.assertIn('/models/openai-images/v1/deployments/*', managed_ai_paths({'apiDefinitions': apis}))

    def test_body_inspection_cannot_be_disabled_for_a_shared_operation_path(self):
        from catalog.standard_apis import infrastructure_api_definitions
        for route in ('/responses', '/RESPONSES', '/responses?view={view}'):
            apis = infrastructure_api_definitions([])
            api = next(a for a in apis if a['name'] == 'openai-inference-v1')
            api['operations'].append({'name': 'read-status', 'method': 'GET', 'urlTemplate': route})
            with self.subTest(route=route), self.assertRaisesRegex(ValueError, 'shared by multiple operations'):
                require_source_routes(apis)

    def test_changed_canonical_mime_does_not_inherit_data_exclusion(self):
        from catalog.standard_apis import infrastructure_api_definitions
        apis = infrastructure_api_definitions([])
        api = next(a for a in apis if a['name'] == 'openai-audio-v1')
        api['authorization']['operationConstraints']['audio-transcriptions']['contentTypes'] = ['application/json']
        self.assertNotIn('g-transcribe', {p['name'] for p in generated_manifest(apis=apis)['profiles']})
        with self.assertRaisesRegex(ValueError, 'changed API input contract'):
            require_source_routes(apis)

    def test_inventory_includes_fixed_session_and_public_binding_models(self):
        apis = [json.loads(p.read_text(encoding='utf-8'))
                for p in (ROOT / 'apps/api-gateway/apis').glob('*.json')]
        inventory = contract_inventory()
        for api in apis:
            expected = set(api.get('websocket', {}).get('session', {}).get('models', []))
            expected.update(c['model'] for c in api.get('authorization', {}).get('operationConstraints', {}).values()
                            if c.get('model'))
            actual = {row['model'] for row in inventory if row['api'] == api['name']}
            self.assertLessEqual(expected, actual)
        self.assertTrue(all(row['model'] for row in inventory
                            if row['api'].startswith('azure-voice-live-')))

    def test_composed_policy_stops_before_exceeding_azure_exclusion_limit(self):
        from operations.waf_policy import desired_policy, exclusion
        from tests.waf.test_gateway_callback_waf import policy
        profile = next(p for p in generated_manifest()['profiles'] if p['name'] == 'g-pii-rest')
        base = policy()
        base['properties']['managedRules']['exclusions'] = [
            exclusion('synthetic_' + str(i), 'REQUEST-941-APPLICATION-ATTACK-XSS', ['941130'])
            for i in range(200)]
        with self.assertRaisesRegex(ValueError, '200 exclusion limit'):
            desired_policy(base, profile, {})

    def test_catalog_contains_no_model_identifier_lists(self):
        catalog = load_contracts()
        text = json.dumps(catalog)
        self.assertNotIn('allowedModels', text)
        models = {row['model'] for row in contract_inventory() if row['model']}
        for model in models:
            self.assertNotIn('"' + model + '"', text)

    def test_all_standard_operations_have_inventory_and_frame_boundary(self):
        inventory = contract_inventory()
        api_files = list((ROOT / 'apps/api-gateway/apis').glob('*.json'))
        expected = {(a['name'], op['name']) for file in api_files
                    for a in [json.loads(file.read_text(encoding='utf-8'))] for op in a.get('operations', [])}
        self.assertEqual({(r['api'], r['operation']) for r in inventory}, expected)
        catalog = load_contracts()
        self.assertTrue(catalog['transportContracts'])
        self.assertTrue(all(t['waf_applicable'] is False and t['transport'] == 'websocket-frame'
                            for t in catalog['transportContracts']))

    def test_only_inspected_profiles_render_the_classified_field_exclusions(self):
        scopes = approved_group_scopes()
        disabled = set(load_contracts()['disabledGatewayProfiles'])
        self.assertEqual(disabled, {'g-chat-completions', 'g-responses', 'g-embeddings', 'g-rerank',
                                    'g-decision', 'g-images', 'g-transcribe', 'g-speech'})
        profiles = generated_manifest()['profiles']
        self.assertEqual({p['name'] for p in profiles if not p['exclusions']}, disabled - {'g-speech'})
        for profile in profiles:
            if profile['name'] in disabled:
                self.assertEqual(profile['scope'], 'gateway')
                self.assertTrue(profile['paths'])
                self.assertTrue(scopes[profile['name']]['fields'])
                continue
            actual = {(e['matchVariable'], e['selectorMatchOperator'], e['selector'])
                      for e in profile['exclusions'] if any('rules' not in g
                          for g in e['exclusionManagedRuleSets'][0]['ruleGroups'])}
            self.assertEqual(actual, scopes[profile['name']]['fields'])

    def test_body_settings_cannot_target_portal_unknown_or_duplicate_profiles(self):
        for name in ('p-generate', 'g-unknown', 'g-speech'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                root = self.tree(folder)
                catalog = load_contracts(root)
                catalog['disabledGatewayProfiles'].append(name)
                (root / CATALOG).write_text(json.dumps(catalog), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'distinct Gateway profiles'):
                    generated_manifest(root)

    def test_deployment_preflight_rejects_drift_before_process_or_azure_work(self):
        from deployment import lifecycle
        with mock.patch('validation.waf_contracts.render', side_effect=ValueError('synthetic manifest drift')), \
                mock.patch.object(lifecycle, 'run') as process:
            with self.assertRaisesRegex(lifecycle.DeploymentError, 'Regenerate and review'):
                lifecycle.local_preflight({})
            process.assert_not_called()

    def test_normalized_omitted_json_default_retains_canonical_scope(self):
        from catalog.standard_apis import infrastructure_api_definitions
        apis = infrastructure_api_definitions([])
        for api in apis:
            for constraint in api.get('authorization', {}).get('operationConstraints', {}).values():
                if constraint.get('bodyFormat') is None and constraint.get('kind') in ('bodyModel', 'statelessResponses'):
                    constraint['bodyFormat'] = 'json'
        selected = {p['name'] for p in require_source_routes(apis)['profiles']}
        self.assertLessEqual({'g-chat-completions', 'g-responses'}, selected)


if __name__ == '__main__':
    unittest.main()
