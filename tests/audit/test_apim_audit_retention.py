"""実コンパイルした監査保存先・条件を評価し、既存Locked環境への追加を確認する。"""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tests.support.configuration_fixtures import profile_options
from tests.waf.test_ssml_waf import GatewayExpression
from tests import REPOSITORY
from deployment.helpers.log_privacy import ARCHIVE_CONTAINERS, EXPORT_TABLES

CORE = REPOSITORY
APIM_CONTAINERS = {'am-apimanagementgatewaylogs', 'am-apimanagementgatewayllmlog',
                   'insights-logs-websocketconnectionlogs'}


class AuditExpression(GatewayExpression):
    """既存ARM評価器に文字列の正規化を追加する。配備条件自体は実ARMから読む。"""
    def resolve(self, item, parameters, index=0):
        if isinstance(item, str) and item.startswith('[') and item.endswith(']'):
            return AuditExpression(item, self.variables).evaluate(parameters, index)
        if isinstance(item, dict):
            return {key: self.resolve(value, parameters, index) for key, value in item.items()}
        if isinstance(item, list):
            return [self.resolve(value, parameters, index) for value in item]
        return item

    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[0] == 'call' and tree[1] in ('toLower', 'replace'):
            values = [self.evaluate(parameters, index, argument, bindings) for argument in tree[2]]
            return values[0].lower() if tree[1] == 'toLower' else values[0].replace(values[1], values[2])
        if tree[0] == 'call' and tree[1] == 'items':
            values = self.evaluate(parameters, index, tree[2][0], bindings)
            return [{'key': key, 'value': value} for key, value in sorted(values.items())]
        if tree[0] == 'call' and tree[1] == 'sub':
            left, right = (self.evaluate(parameters, index, operand, bindings) for operand in tree[2])
            return left - right
        return super().evaluate(parameters, index, tree, bindings)


class ApimAuditRetentionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bicep = os.environ.get('BICEP_CLI') or shutil.which('bicep') or str(Path.home() / '.azure/bin/bicep')
        if not Path(bicep).is_file():
            raise unittest.SkipTest('A local Bicep compiler is required')
        with tempfile.TemporaryDirectory(prefix='core-audit-retention-') as folder:
            result = subprocess.run([bicep, 'build', str(CORE / 'infra/main.bicep'), '--stdout', '--no-restore'],
                                    env={**os.environ, 'DOTNET_BUNDLE_EXTRACT_BASE_DIR': folder},
                                    capture_output=True, text=True, encoding='utf-8', check=False)
            if result.returncode:
                raise AssertionError(result.stderr)
            main = json.loads(result.stdout)
        cls.main_variables = main['variables']
        cls.module = next(resource for resource in main['resources']
                          if resource.get('name') == "[format('{0}-monitoring', variables('stem'))]")
        cls.template = cls.module['properties']['template']
        resources = cls.template['resources']
        cls.resources = resources.values() if isinstance(resources, dict) else resources
        cls.policy = next(resource for resource in cls.resources
                          if resource['type'].endswith('/immutabilityPolicies'))
        cls.export = next(resource for resource in cls.resources if resource['type'].endswith('/dataExports'))

    def parameters(self, profile='prod', **overrides):
        result = {key: copy.deepcopy(value['defaultValue'])
                  for key, value in self.template['parameters'].items() if 'defaultValue' in value}
        result.update(productName='fixture', environmentName=profile, resourceStem=profile + '-fixture',
                      location='japaneast', documentIntelligenceLocation='eastus2',
                      documentIntelligenceAuditStorageName=f'st{profile}fixtured4a05c', payloadAuditEnabled=True)
        options = profile_options(profile, CORE)['monitoring']
        main_parameters = {'configuration': {'monitoring': options}}
        for key in ('auditImmutabilityMode', 'auditRetentionDays', 'auditStorageSku', 'auditPayloadTiers'):
            expression = self.module['properties']['parameters'][key]['value']
            result[key] = AuditExpression(expression, self.main_variables).evaluate(main_parameters)
        result.update(overrides)
        return result

    def evaluate(self, value, parameters, index=0):
        return AuditExpression(value, self.template['variables']).evaluate(parameters, index)

    def definitions(self, parameters):
        return self.evaluate("[variables('containerDefinitions')]", parameters)

    def policy_ids(self, parameters):
        expression = next(value['input'] for value in self.template['variables']['copy']
                          if value['name'] == 'policyIds')
        return [self.evaluate(expression, parameters, index)
                for index in range(len(self.definitions(parameters)))]

    def selected(self, parameters):
        return [item['name'] for index, item in enumerate(self.definitions(parameters))
                if self.evaluate(self.policy['condition'], parameters, index)]

    def test_production_protects_gateway_and_windows_management_audit_in_the_platform_collector(self):
        params = self.parameters()
        self.assertEqual(params['auditImmutabilityMode'], 'Locked')
        definitions = self.definitions(params)
        platform = {item['name'] for item in definitions if item['accountIndex'] == 0}
        self.assertEqual(platform, ARCHIVE_CONTAINERS['collectPlatform'] - {'gateway-audit-index'})
        self.assertNotIn('gateway-audit-payload', self.selected(params))
        self.assertTrue(any('/gateway-audit-payload/immutabilityPolicies/default' in path for path in self.policy_ids(params)))
        self.assertEqual({item['name'] for item in definitions if item['accountIndex'] == 1}, ARCHIVE_CONTAINERS['collectDocumentIntelligence'])
        self.assertTrue(APIM_CONTAINERS <= platform)
        self.assertTrue(APIM_CONTAINERS <= set(self.selected(params)))
        self.assertIn('am-event', platform)
        self.assertIn('am-event', self.selected(params))
        self.assertIn('Event', self.evaluate(self.export['properties']['tableNames'], params))
        self.assertEqual(self.evaluate(self.policy['properties']['immutabilityPeriodSinceCreationInDays'], params), 2557)
        self.assertTrue(self.policy['properties']['allowProtectedAppendWrites'])

    def test_archive_protects_optional_agent_content_without_enabling_it_on_initial_build(self):
        expression = self.export['properties']['tableNames']
        self.assertEqual(set(self.evaluate(expression, self.parameters())), set(EXPORT_TABLES))
        self.assertIn('am-appgenaicontent', self.selected(self.parameters()))
        self.assertEqual(set(self.evaluate(expression, self.parameters(preserveAgentContentExport=True))),
                         {*EXPORT_TABLES, 'AppGenAIContent'})

    def test_dedicated_foundry_collectors_use_existing_direct_archive_policy(self):
        dedicated = [
            {"key": "collectFoundry-language-japaneast", "name": "stfixturelb98f7", "role": "language", "location": "japaneast"},
            {"key": "collectFoundry-audio-eastus2", "name": "stfixturea4a05c", "role": "audio", "location": "eastus2"},
            {"key": "collectFoundry-creative-japaneast", "name": "stfixturecb98f7", "role": "creative", "location": "japaneast"},
            {"key": "collectFoundry-workflow-eastus2", "name": "stfixturew4a05c", "role": "workflow", "location": "eastus2"},
        ]
        params = self.parameters(foundryAuditCollectors=dedicated)
        definitions = self.definitions(params)
        accounts = self.evaluate("[variables('auditAccounts')]", params)
        self.assertEqual(accounts[1], {'key': 'collectDocumentIntelligence', 'location': params['documentIntelligenceLocation'],
                                       'name': params['documentIntelligenceAuditStorageName']})
        self.assertEqual(accounts[2:], dedicated)
        foundry = ARCHIVE_CONTAINERS['collectFoundry']
        platform = [item['name'] for item in definitions if item['accountIndex'] == 0]
        self.assertEqual(set(platform), ARCHIVE_CONTAINERS['collectPlatform'] - {'gateway-audit-index'})
        self.assertEqual(len(platform), len(set(platform)))
        for index, account in enumerate(accounts[2:], 2):
            self.assertEqual({item['name'] for item in definitions if item['accountIndex'] == index}, foundry)
            for name in foundry:
                suffix = f"/{account['name']}/default/{name}/immutabilityPolicies/default"
                self.assertTrue(any(policy_id.endswith(suffix) for policy_id in self.policy_ids(params)))

    def test_nonproduction_profiles_create_unlocked_policies_with_their_hold_periods(self):
        for profile in ('stg', 'dev'):
            with self.subTest(profile=profile):
                params = self.parameters(profile)
                self.assertTrue(APIM_CONTAINERS <= set(self.selected(params)))
                self.assertNotIn('gateway-audit-payload', self.selected(params))
                self.assertTrue(any('/gateway-audit-payload/immutabilityPolicies/default' in path for path in self.policy_ids(params)))
                self.assertEqual(params['auditImmutabilityMode'], 'Unlocked')
                self.assertEqual(self.evaluate(self.policy['properties']['immutabilityPeriodSinceCreationInDays'], params), 21)

    def test_payload_tiers_and_index_retention_apply_to_platform_block_blobs_in_every_profile(self):
        policy = next(resource for resource in self.resources
                      if resource['type'].endswith('/managementPolicies'))
        expression = AuditExpression(policy['name'], self.template['variables'])
        for profile, retention_days, archive_days, tier_change_days in (
            ('prod', 2557, 1095, 30), ('stg', 21, 16, 2), ('dev', 21, 16, 2),
        ):
            with self.subTest(profile=profile):
                params = self.parameters(profile)
                self.assertEqual(expression.evaluate(params), f'st{profile}fixtureplat/default')
                rules = expression.resolve(policy['properties']['policy']['rules'], params)
                index_rule, = [rule for rule in rules if rule['name'] == 'GatewayPayloadIndexRetention']
                self.assertEqual(index_rule['definition']['actions']['baseBlob']['delete'],
                                 {'daysAfterCreationGreaterThan': retention_days})
                tiers, = [rule for rule in rules if rule['name'] == 'GatewayPayloadTiers']
                self.assertEqual(tiers['definition'], {
                    'filters': {'blobTypes': ['blockBlob'], 'prefixMatch': ['gateway-audit-payload/']},
                    'actions': {'baseBlob': {
                        'tierToCold': {'daysAfterCreationGreaterThan': 1},
                        'tierToArchive': {'daysAfterModificationGreaterThan': archive_days,
                                          'daysAfterLastTierChangeGreaterThan': tier_change_days},
                    }},
                })

    def test_existing_inputs_without_tier_days_keep_the_previous_lifecycle(self):
        policy = next(resource for resource in self.resources
                      if resource['type'].endswith('/managementPolicies'))
        rules = policy['properties']['policy']['rules']
        expression = AuditExpression(policy['name'], self.template['variables'])
        for retention_days in (7, 2557):
            with self.subTest(retention_days=retention_days):
                params = self.parameters(auditPayloadTiers={}, auditRetentionDays=retention_days)
                resolved = expression.resolve(rules, params)
                self.assertEqual([rule['name'] for rule in resolved], ['GatewayPayloadIndexRetention'] + (
                    ['GatewayPayloadTiers'] if retention_days == 2557 else []))
                if retention_days == 2557:
                    self.assertEqual(resolved[-1]['definition']['actions']['baseBlob'], {
                        'tierToCold': {'daysAfterCreationGreaterThan': 1},
                        'tierToArchive': {'daysAfterModificationGreaterThan': 1095,
                                          'daysAfterLastTierChangeGreaterThan': 30},
                    })

    def test_retained_container_policies_only_add_two_missing_apim_categories(self):
        params = self.parameters()
        definitions = self.definitions(params)
        added = APIM_CONTAINERS - {'insights-logs-websocketconnectionlogs'}
        params['retainedAuditImmutabilityPolicyIds'] = [policy_id.upper()
            for definition, policy_id in zip(definitions, self.policy_ids(params))
            if definition['name'] not in added]
        self.assertEqual(set(self.selected(params)), added)
        self.assertEqual(self.module['properties']['parameters']['retainedAuditImmutabilityPolicyIds'],
                         {'value': "[parameters('retainedAuditImmutabilityPolicyIds')]"})

    def test_repeat_preserves_all_locks_and_native_core_phase_does_not_put_policies(self):
        params = self.parameters()
        params['retainedAuditImmutabilityPolicyIds'] = self.policy_ids(params)
        self.assertEqual(self.selected(params), [])
        self.assertEqual(self.selected(self.parameters(manageAuditImmutabilityPolicies=False)), [])


if __name__ == '__main__':
    unittest.main()
