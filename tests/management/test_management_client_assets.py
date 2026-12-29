"""App の実構築出力から作る保守台帳と失敗時の境界を確認する。"""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from deployment.helpers import management_client_assets as assets
from deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_KEYS
from deployment.helpers.log_privacy import foundry_audit_collectors
from deployment.helpers.management_inventory import validate_inventory
from deployment import lifecycle
from tests.support.management_fixtures import client_core_outputs


def fixture():
    config = {'subscriptionId': '11111111-1111-4111-8111-111111111111',
              'tenantId': '22222222-2222-4222-8222-222222222222', 'resourceStem': 'test-fixture',
              'productName': 'fixture', 'environmentName': 'test', 'location': 'japaneast', 'tags': {},
              'documentIntelligenceLocation': 'eastus2', 'foundryLocations': dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, 'eastus2'),
              'resourceGroupNames': {kind: 'rg-test-fixture-' + kind for kind in ('svc', 'monitor', 'maint')}}
    state = {key: config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem')}
    state['outputs'] = client_core_outputs(config)
    targets = assets._expected_targets(config)
    expected = targets['portal']
    outputs = {'managementMaintenance': copy.deepcopy(expected)}
    return config, state, outputs


class AssetTransport:
    def __init__(self, config, state, *, os_type='Windows'):
        self.config, self.inventory, self.calls = config, state['outputs']['managementClientInventory'], []
        self.os_type = os_type
        self.environments = assets.expected_maintenance_environments(config, state)
        self.targets = assets._expected_targets(config)

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        target = path.split('?', 1)[0]
        tags = {'azd-product': self.config['productName'], 'azd-env-name': self.config['environmentName']}
        resource_type = target.split('/providers/')[-1].rsplit('/', 1)[0]
        if target == self.inventory['managementVmId']:
            return {'statusCode': 200, 'body': {'id': target, 'type': 'Microsoft.Compute/virtualMachines', 'tags': tags,
                'identity': {'principalId': self.inventory['managementPrincipalId']}, 'properties': {'provisioningState': 'Succeeded', 'storageProfile': {'osDisk': {'osType': self.os_type}}}}}
        if '/connectionPolicies/' in target:
            return {'statusCode': 200, 'body': {'id': target, 'properties': {'connectionType': 'Proxy'}}}
        if '/Microsoft.Sql/servers/' in target:
            return {'statusCode': 200, 'body': {'id': target, 'type': 'Microsoft.Sql/servers/databases', 'tags': tags,
                'properties': {'status': 'Online'}}}
        properties = {'provisioningState': 'Succeeded'}
        for component, targets in self.targets.items():
            if target in [*targets['applicationIds'], *targets['jobIds']]:
                properties['managedEnvironmentId'] = self.environments[component]
                break
        return {'statusCode': 200, 'body': {'id': target, 'type': resource_type, 'tags': tags, 'properties': properties}}


class ManagementClientAssetTests(unittest.TestCase):
    def test_missing_or_foreign_core_inventory_is_not_inferred_from_names(self):
        config, state, _ = fixture()
        for bad in ({}, {'outputs': {}}, {**state, 'subscriptionId': 'other'}):
            with self.subTest(state=bad), self.assertRaises(ValueError):
                assets.management_client_inventory(config, bad)
        state['outputs']['managementClientInventory']['applications'] = ['/another/application']
        with self.assertRaises(ValueError):
            assets.management_client_inventory(config, state)

    def test_constructed_inventory_requires_the_role_specific_archive_and_its_containers(self):
        config, state, _ = fixture()
        config['foundryLocations']['foundryAudio'] = 'westus3'
        archive = next(row for row in foundry_audit_collectors(config) if row['role'] == 'audio')
        state['outputs'] = client_core_outputs(config)
        outputs = state['outputs']
        storage = outputs['auditStorage']
        inventory = outputs['managementClientInventory']
        account_id = storage[archive['key']]['id']
        removed = next(account for account in inventory['auditStorage'] if account['id'] == account_id)
        inventory['auditStorage'].remove(removed)
        with self.assertRaisesRegex(ValueError, 'differs from its exact constructed containers'):
            assets.management_client_inventory(config, state)
        inventory['auditStorage'].append(removed)
        self.assertEqual(assets.management_client_inventory(config, state)['auditStorage'], inventory['auditStorage'])

    def test_constructed_inventory_normalizes_azure_cli_sql_resource_groups(self):
        config, state, _ = fixture()
        inventory = state['outputs']['managementClientInventory']
        targets = assets._expected_targets(config)
        databases = [
            {'alias': 'credentials', 'id': targets['gateway']['sqlDatabaseIds'][0]},
            {'alias': 'portal', 'id': targets['portal']['sqlDatabaseIds'][0]},
        ]
        inventory['sqlDatabases'] = [
            {**database, 'resourceGroup': config['resourceGroupNames']['svc'].upper()}
            for database in databases
        ]
        original = copy.deepcopy(state)

        self.assertEqual(assets.management_client_inventory(config, state)['sqlDatabases'], databases)
        self.assertEqual(state, original)
        with self.assertRaisesRegex(ValueError, 'Use only the two constructed SQL database aliases'):
            validate_inventory(inventory)

    def test_azure_cli_sql_resource_group_cannot_override_inventory_scope(self):
        config, state, _ = fixture()
        inventory = state['outputs']['managementClientInventory']
        service_group = config['resourceGroupNames']['svc']
        database_id = assets._expected_targets(config)['gateway']['sqlDatabaseIds'][0]
        expected = {'alias': 'credentials', 'id': database_id, 'resourceGroup': service_group}
        other_group = 'rg-other-fixture'
        other_subscription_id = database_id.replace(config['subscriptionId'], config['tenantId'])
        other_group_id = database_id.replace(service_group, other_group)
        cases = {
            'misleading group': {**expected, 'resourceGroup': other_group},
            'invalid group type': {**expected, 'resourceGroup': 123},
            'unknown field': {**expected, 'unexpected': 'synthetic'},
            'different subscription': {**expected, 'id': other_subscription_id},
            'different group in both fields': {**expected, 'resourceGroup': other_group, 'id': other_group_id},
        }
        for case, entry in cases.items():
            with self.subTest(case=case), self.assertRaises(ValueError):
                inventory['sqlDatabases'] = [entry]
                assets.management_client_inventory(config, state)

    def test_other_app_scope_is_rejected_before_any_azure_calls(self):
        config, state, outputs = fixture()
        outputs['managementMaintenance']['jobIds'] = ['/another/job']
        transport = mock.Mock()
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(ValueError, 'another constructed scope'):
            assets.update_management_client_assets(config, state, outputs, transport,
                component='portal', repository=Path(root))
        transport.request.assert_not_called()

    def test_sql_target_requires_the_constructed_user_database_and_alias(self):
        config, state, outputs = fixture()
        for invalid in ('master', 'another-database', 'credentials'):
            changed = copy.deepcopy(outputs)
            changed['managementMaintenance']['sqlDatabaseIds'] = [outputs['managementMaintenance']['sqlDatabaseIds'][0].rsplit('/', 1)[0] + '/' + invalid]
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'exact constructed user database'):
                assets._merge_outputs(config, state['outputs']['managementClientInventory'], changed, 'portal')
        combined, _ = assets._merge_outputs(config, state['outputs']['managementClientInventory'], outputs, 'portal')
        self.assertEqual(combined['sqlDatabases'], [{'alias': 'portal', 'id': outputs['managementMaintenance']['sqlDatabaseIds'][0]}])
        swapped = copy.deepcopy(state)
        swapped['outputs']['managementClientInventory'] = combined
        swapped['outputs']['managementClientInventory']['sqlDatabases'][0]['alias'] = 'credentials'
        with self.assertRaisesRegex(ValueError, 'alias'):
            assets.management_client_inventory(config, swapped)

    def test_maintenance_inventory_rejects_invalid_sql_ids_and_duplicates(self):
        config, state, _ = fixture()
        baseline = state['outputs']['managementClientInventory']
        for component, targets in assets._expected_targets(config).items():
            baseline, _ = assets._merge_outputs(config, baseline, {'managementMaintenance': targets}, component)
        self.assertEqual(validate_inventory(baseline), baseline)
        base, original = baseline['sqlDatabases']
        for replacement in (
            {**base, 'id': base['id'].rsplit('/', 1)[0] + '/master'},
            {**base, 'id': base['id'].replace(baseline['subscriptionId'], baseline['tenantId'])},
            {**base, 'alias': original['alias']},
            {**base, 'id': original['id']},
            {**base, 'id': base['id'] + ';TrustServerCertificate=yes'},
        ):
            with self.assertRaisesRegex(ValueError, 'duplicate, foreign or system database'):
                validate_inventory({**baseline, 'sqlDatabases': [replacement, original]})

    def test_core_gateway_portal_inventory_merge_is_additive_and_idempotent(self):
        config, state, _ = fixture()
        original = copy.deepcopy(state['outputs']['managementClientInventory'])
        combined = copy.deepcopy(original)
        for component in ('gateway', 'portal', 'gateway', 'portal'):
            combined, _ = assets._merge_outputs(config, combined,
                {'managementMaintenance': assets._expected_targets(config)[component]}, component)
        self.assertEqual(combined['environments'], original['environments'])
        self.assertEqual(len(combined['sqlDatabases']), 2)
        self.assertEqual({item['alias'] for item in combined['sqlDatabases']}, {'credentials', 'portal'})
        self.assertEqual(state['outputs']['managementClientInventory'], original)

    def test_split_environment_requires_both_core_ids_and_exact_gateway_scope(self):
        config, state, _ = fixture()
        invalid = copy.deepcopy(state)
        invalid['outputs']['managementClientInventory']['environments'].pop()
        with self.assertRaisesRegex(ValueError, 'both required'):
            assets.management_client_inventory(config, invalid)
        invalid = copy.deepcopy(state)
        invalid['outputs']['brokerPlatform']['environmentId'] = state['outputs']['managementClientInventory']['environments'][0]
        with self.assertRaisesRegex(ValueError, 'Broker maintenance environment'):
            assets.management_client_inventory(config, invalid)
        outputs = {'managementMaintenance': assets._expected_targets(config)['gateway']}
        transport = AssetTransport(config, state)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(lifecycle, 'protected_json') as record:
            self.assertTrue(assets.update_management_client_assets(config, state, outputs, transport,
                component='gateway', repository=Path(root))['inventoryRecorded'])
        self.assertEqual(record.call_args.args[1]['inventory']['environments'],
                         state['outputs']['managementClientInventory']['environments'])
        transport = AssetTransport(config, state)
        original = transport.request

        def wrong_parent(method, path, body=None):
            result = original(method, path, body)
            if '/jobs/' in path and '-schema?' in path:
                result['body']['properties']['environmentId'] = transport.environments['portal']
            return result

        transport.request = wrong_parent
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(ValueError, 'outside the constructed ACA'):
            assets.update_management_client_assets(config, state, outputs, transport,
                component='gateway', repository=Path(root))
        self.assertFalse(any(method == 'PUT' for method, path, body in transport.calls))

    def test_sql_redirect_policy_is_rejected_before_client_asset_changes(self):
        config, state, outputs = fixture()
        transport = AssetTransport(config, state)
        original = transport.request
        def request(method, path, body=None):
            result = original(method, path, body)
            if '/connectionPolicies/' in path:
                result['body']['properties']['connectionType'] = 'Redirect'
            return result
        transport.request = request
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(ValueError, 'TCP1433 Proxy'):
            assets.update_management_client_assets(config, state, outputs, transport,
                component='portal', repository=Path(root))
        self.assertFalse(any(method == 'PUT' for method, path, body in transport.calls))

    def test_portal_outside_the_expected_aca_stops_client_preparation(self):
        config, state, outputs = fixture()
        transport = AssetTransport(config, state)
        original_request = transport.request

        def request(method, path, body=None):
            result = original_request(method, path, body)
            if '/containerApps/' in path and '-portal?' in path:
                result['body']['properties']['environmentId'] = '/synthetic/another-environment'
            return result

        transport.request = request
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(ValueError, 'outside the constructed ACA'):
            assets.update_management_client_assets(config, state, outputs, transport,
                component='portal', repository=Path(root))
        self.assertFalse(any(method == 'PUT' for method, path, body in transport.calls))

    def test_sql_initialization_excludes_portal_until_application_exists(self):
        config, state, outputs = fixture()
        outputs['managementMaintenance']['applicationIds'] = []
        merged, additions = assets._merge_outputs(config, state['outputs']['managementClientInventory'], outputs, 'portal')
        self.assertEqual(merged['applications'], state['outputs']['managementClientInventory']['applications'])
        self.assertFalse(any('/containerApps/' in target for target in additions))

    def test_unrelated_storage_in_the_same_monitor_group_and_unknown_container_are_rejected(self):
        for change in ('other-storage', 'other-container', 'other-workspace-id', 'other-vm-principal'):
            config, state, outputs = fixture()
            inventory = state['outputs']['managementClientInventory']
            if change == 'other-storage':
                inventory['auditStorage'][0]['id'] = inventory['auditStorage'][0]['id'].rsplit('/', 1)[0] + '/stunrelatedfixture'
            elif change == 'other-container':
                inventory['auditStorage'][0]['containers'].append('unrelated-container')
            elif change == 'other-workspace-id':
                inventory['workspace']['customerId'] = '77777777-7777-4777-8777-777777777777'
            else:
                inventory['managementPrincipalId'] = '77777777-7777-4777-8777-777777777777'
            transport = mock.Mock()
            with tempfile.TemporaryDirectory() as root, self.subTest(change=change), self.assertRaises(ValueError):
                assets.update_management_client_assets(config, state, outputs, transport,
                    component='portal', repository=Path(root))
            transport.request.assert_not_called()

    def test_records_windows_inventory_in_protected_workspace_without_arm_writes(self):
        config, state, outputs = fixture()
        original = copy.deepcopy(state)
        transport = AssetTransport(config, state)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(lifecycle, 'protected_json') as record:
            result = assets.update_management_client_assets(config, state, outputs, transport,
                component='portal', repository=Path(root))
            self.assertEqual(result, {'inventoryRecorded': True, 'runtimeVerified': False})
            path, saved = record.call_args.args
            self.assertEqual(path, Path(root).resolve() / '.local/test/state/management-client-inventory.json')
            self.assertCountEqual(saved['inventory']['jobs'], [
                *outputs['managementMaintenance']['jobIds'], *transport.targets['gateway']['jobIds']])
        self.assertTrue(all(method == 'GET' for method, _, _ in transport.calls))
        self.assertEqual(state, original)

    def test_inventory_is_rebuilt_from_current_vm_and_other_owned_apps_even_without_prior_records(self):
        config, state, outputs = fixture()
        inventory = state['outputs']['managementClientInventory']
        stale = {**inventory, 'managementPrincipalId': '77777777-7777-4777-8777-777777777777',
                 'jobs': ['/unrelated/job']}
        for old in (None, '{', json.dumps({'inventory': stale})):
            transport = AssetTransport(config, state)
            with self.subTest(old=old), tempfile.TemporaryDirectory() as root, \
                    mock.patch.object(assets, 'check_private_permissions') as permissions, \
                    mock.patch.object(lifecycle, 'protected_json') as record:
                path = Path(root).resolve() / '.local/test/state/management-client-inventory.json'
                if old is not None:
                    path.parent.mkdir(parents=True)
                    path.write_text(old, encoding='utf-8')
                assets.update_management_client_assets(config, state, outputs, transport,
                    component='portal', repository=Path(root))
                self.assertEqual(permissions.call_count, 0 if old is None else 2)
                saved = record.call_args.args[1]['inventory']
                self.assertEqual(saved['managementPrincipalId'], inventory['managementPrincipalId'])
                self.assertCountEqual(saved['jobs'], [
                    *outputs['managementMaintenance']['jobIds'], *transport.targets['gateway']['jobIds']])
                self.assertFalse(any('/unrelated/' in path for _, path, _ in transport.calls))

    def test_other_app_absent_is_optional_but_foreign_or_unreadable_targets_are_rejected(self):
        config, state, outputs = fixture()
        for case in ('missing', 'foreign', 'forbidden', 'wrong-parent'):
            transport = AssetTransport(config, state)
            original = transport.request
            gateway = transport.targets['gateway']

            def request(method, path, body=None):
                reply = original(method, path, body)
                if path.split('?')[0] in [*gateway['applicationIds'], *gateway['jobIds']]:
                    if case in ('missing', 'forbidden'):
                        return {'statusCode': 404 if case == 'missing' else 403}
                    if case == 'foreign':
                        reply['body']['tags']['azd-env-name'] = 'other'
                    if case == 'wrong-parent':
                        reply['body']['properties']['managedEnvironmentId'] = transport.environments['portal']
                return reply

            transport.request = request
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root, \
                    mock.patch.object(lifecycle, 'protected_json') as record:
                if case == 'missing':
                    assets.update_management_client_assets(config, state, outputs, transport,
                        component='portal', repository=Path(root))
                    saved = record.call_args.args[1]['inventory']
                    self.assertEqual(saved['jobs'], outputs['managementMaintenance']['jobIds'])
                else:
                    with self.assertRaises((ValueError, RuntimeError)):
                        assets.update_management_client_assets(config, state, outputs, transport,
                            component='portal', repository=Path(root))
                    record.assert_not_called()

    def test_linux_vm_does_not_advance_windows_inventory(self):
        config, state, outputs = fixture()
        transport = AssetTransport(config, state, os_type='Linux')
        with tempfile.TemporaryDirectory() as root, mock.patch.object(lifecycle, 'protected_json') as record:
            with self.assertRaisesRegex(ValueError, 'VM instance identity'):
                assets.update_management_client_assets(config, state, outputs, transport,
                    component='portal', repository=Path(root))
        record.assert_not_called()


if __name__ == '__main__':
    unittest.main()
