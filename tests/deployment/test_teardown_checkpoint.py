"""CAEの削除で取得できなくなる管理RGのIDを、変更前に保護保存する。"""
import contextlib
import copy
import io
import json
import unittest
from unittest import mock

from tests.support.lifecycle_fixtures import LifecycleFixture, lifecycle
from deployment.helpers import cleanup
from tests.support.cleanup_fixtures import FakeTransport


class TeardownCheckpointTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.state = lifecycle.state_from_outputs(self.config, self.outputs())
        lifecycle.protected_json((self.paths.state / "latest.json"), self.state)
        prefix = "/subscriptions/" + self.config["subscriptionId"] + "/resourceGroups/"
        self.inventory = [{
            "environmentId": prefix + self.config["resourceGroupNames"]["svc"]
                + "/providers/Microsoft.App/managedEnvironments/cae-" + self.config["resourceStem"],
            "resourceGroupId": prefix + "ME-fixture-application",
        }]

    def run_hook(self, command):
        with mock.patch.object(lifecycle, "load_configuration", return_value=self.config), \
             mock.patch.object(lifecycle, "ArmTransport"), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return lifecycle.main([command, "--config", str(self.paths.params)])

    def test_interrupted_predown_preserves_inventory_for_postdown(self):
        def interrupted(source, state, transport, *, checkpoint, recover_build_workers):
            checkpoint(self.inventory)
            saved = json.loads((self.paths.state / "latest.json").read_text())
            self.assertEqual(saved["applicationInfrastructure"], self.inventory)
            self.assertEqual(saved["outputs"], self.state["outputs"])
            self.assertEqual(state["applicationInfrastructure"], self.inventory)
            recover_build_workers()
            raise cleanup.CleanupError("cleanup-pending", "Fixture deletion is pending")

        with mock.patch.object(cleanup, "pre_down", side_effect=interrupted), \
             mock.patch("deployment.helpers.build_worker.recover_workers") as recover:
            self.assertEqual(self.run_hook("predown"), 1)
        recover.assert_called_once_with(self.config, mock.ANY, stop_active=True)
        self.assertFalse((self.root / ".local/test/state/cleanup-predown.json").exists())

        def finish(source, state, transport):
            self.assertEqual(state["applicationInfrastructure"], self.inventory)
            return {"status": "complete"}

        with mock.patch.object(cleanup, "post_down", side_effect=finish), \
             mock.patch.object(lifecycle, "remove_ingress_secrets"):
            self.assertEqual(self.run_hook("postdown"), 0)

    def test_checkpoint_write_failure_stops_before_cleanup_continues(self):
        mutations = []
        write = lifecycle.protected_json

        def fail_checkpoint(path, value):
            if path == self.paths.state / "latest.json":
                raise OSError("fixture storage unavailable")
            return write(path, value)

        def execute(source, state, transport, *, checkpoint, recover_build_workers):
            checkpoint(self.inventory)
            recover_build_workers()
            mutations.append("delete")

        with mock.patch.object(lifecycle, "protected_json", side_effect=fail_checkpoint), \
             mock.patch.object(cleanup, "pre_down", side_effect=execute) as operation:
            self.assertEqual(self.run_hook("predown"), 1)
        operation.assert_called_once()
        self.assertEqual(mutations, [])
        self.assertEqual(json.loads((self.paths.state / "latest.json").read_text()), self.state)

    def test_missing_core_state_stops_without_starting_cleanup(self):
        (self.paths.state / "latest.json").unlink()
        with mock.patch.object(cleanup, "pre_down") as operation:
            self.assertEqual(self.run_hook("predown"), 1)
        operation.assert_not_called()
        self.assertFalse(self.paths.parameters.exists())

    def test_rebuild_preserves_checkpoint_through_monitoring_and_core_then_checks_old_and_new_groups(self):
        self.state['applicationInfrastructure'] = copy.deepcopy(self.inventory)
        lifecycle.protected_json((self.paths.state / "latest.json"), self.state)
        transport = mock.Mock()
        transport.request.return_value = {'statusCode': 404, 'body': None, 'headers': {}}
        with mock.patch.object(lifecycle, 'local_preflight'), mock.patch.object(lifecycle, 'azure_preflight'), \
             mock.patch.object(lifecycle, 'register_providers'), \
             mock.patch.object(lifecycle, 'load_secret_inputs', return_value={}), \
             mock.patch.object(lifecycle, 'prepare_ingress_secrets', return_value={}), \
             mock.patch.object(lifecycle, 'ArmTransport', return_value=transport), \
             mock.patch.object(lifecycle, 'capacity_preflight'), \
             mock.patch.object(lifecycle, 'deploy_monitoring', return_value=self.outputs()), \
             mock.patch.object(lifecycle, 'lock_and_verify_policies'), \
             mock.patch.object(lifecycle, 'configure_app_insights_cap'), \
             mock.patch.object(lifecycle, 'discover_existing_network_security_groups', return_value=[]), \
             mock.patch.object(lifecycle, 'discover_existing_route_table_routes', return_value={}), \
             mock.patch.object(lifecycle, 'discover_existing_apim_hostnames', return_value={}), \
             mock.patch.object(lifecycle, 'discover_existing_portal_app', return_value=False), \
             mock.patch.object(lifecycle, 'discover_existing_apim_egress_fqdns', return_value=[]), \
             contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        self.assertEqual(json.loads((self.paths.state / "latest.json").read_text())['applicationInfrastructure'], self.inventory)

        outputs = {**self.outputs(), 'endpoints': {'public': 'https://gateway.example.test'}}
        response = self.core_completion_response(outputs)
        with mock.patch.object(lifecycle, 'run', side_effect=[{'CORE_DEPLOYMENT_NAME': 'rebuilt-core'}, response]), \
             mock.patch.object(lifecycle, 'ArmTransport'), \
             mock.patch.object(lifecycle, 'ensure_management_patch_logs'), \
             mock.patch.object(lifecycle, 'verify_apim_endpoint', return_value={'enabled': False}), \
             contextlib.redirect_stdout(io.StringIO()):
            lifecycle.postprovision(self.config)
        rebuilt = json.loads((self.paths.state / "latest.json").read_text())
        self.assertEqual(rebuilt['applicationInfrastructure'], self.inventory)
        self.assertEqual(rebuilt['outputs'], outputs)

        new_group = self.inventory[0]['resourceGroupId'] + '-rebuilt'
        environment = self.inventory[0]['environmentId']
        subnet = (cleanup._rg_id(self.config, 'nw') + '/providers/Microsoft.Network/virtualNetworks/vnet-'
                  + self.config['resourceStem'] + '/subnets/PortalSubnet')
        remaining = FakeTransport({environment: {
            'id': environment, 'name': environment.rsplit('/', 1)[-1], 'type': 'Microsoft.App/managedEnvironments',
            'location': self.config['location'],
            'tags': {'azd-product': self.config['productName'], 'azd-env-name': self.config['environmentName']},
            'properties': {'provisioningState': 'Succeeded', 'infrastructureResourceGroup': new_group.rsplit('/', 1)[-1],
                           'vnetConfiguration': {'infrastructureSubnetId': subnet}},
        }})
        snapshots = []
        with mock.patch.object(cleanup, 'load_configuration', return_value=self.config):
            result = cleanup.pre_down('fixture.json', rebuilt, remaining, max_checks=2, wait_seconds=0,
                apim_max_checks=2, apim_wait_seconds=0, sleep=lambda _: None, checkpoint=snapshots.append)
        self.assertEqual({item['resourceGroupId'] for item in snapshots[0]},
                         {self.inventory[0]['resourceGroupId'], new_group})
        self.assertEqual(result['portal']['applicationInfrastructure'], snapshots[0])
        rebuilt['applicationInfrastructure'] = snapshots[0]
        pending = FakeTransport({self.inventory[0]['resourceGroupId']: {'id': self.inventory[0]['resourceGroupId']}})
        with mock.patch.object(cleanup, 'load_configuration', return_value=self.config), \
             self.assertRaises(cleanup.CleanupError) as raised:
            cleanup.post_down('fixture.json', rebuilt, pending, max_checks=2, wait_seconds=0, sleep=lambda _: None)
        self.assertEqual(raised.exception.code, 'application-infrastructure-remains')
        self.assertFalse(pending.mutations())

    def test_foreign_or_invalid_checkpoint_blocks_rebuild_before_local_or_azure_changes(self):
        invalid = [None, [], [self.state], 'invalid-state']
        for key in ('subscriptionId', 'tenantId', 'resourceStem'):
            invalid.append({**self.state, key: 'different-environment', 'applicationInfrastructure': self.inventory})
        invalid.append({**self.state, 'resourceGroupNames': {}, 'applicationInfrastructure': self.inventory})
        for inventory in (None, {}, [{}], [{**self.inventory[0], 'resourceGroupId': cleanup._rg_id(self.config, 'svc')}]):
            invalid.append({**self.state, 'applicationInfrastructure': inventory})
        for state in invalid:
            lifecycle.protected_json((self.paths.state / "latest.json"), state)
            original = (self.paths.state / "latest.json").read_bytes()
            with self.subTest(state=state), mock.patch.object(lifecycle, 'local_preflight') as local, \
                 mock.patch.object(lifecycle, 'run') as cli, mock.patch.object(lifecycle, 'deploy_monitoring') as deploy:
                with self.assertRaises(lifecycle.DeploymentError):
                    lifecycle.preprovision(self.config)
                self.assertEqual(self.run_hook('preprovision'), 1)
                with self.assertRaises(lifecycle.DeploymentError):
                    lifecycle._save_deployment_state(self.config, self.outputs())
            local.assert_not_called()
            cli.assert_not_called()
            deploy.assert_not_called()
            self.assertEqual((self.paths.state / "latest.json").read_bytes(), original)

    def test_state_without_checkpoint_cannot_replace_another_environment(self):
        path = self.paths.state / "latest.json"
        lifecycle.protected_json(path, {**self.state, 'resourceStem': 'another-environment'})
        before = path.read_bytes()
        with self.assertRaisesRegex(lifecycle.DeploymentError, 'different infrastructure environment'):
            lifecycle._save_deployment_state(self.config, self.outputs())
        self.assertEqual(path.read_bytes(), before)

    def test_owned_state_without_checkpoint_keeps_existing_rebuild_behavior(self):
        saved = lifecycle._save_deployment_state(self.config, self.outputs())
        self.assertEqual(saved, lifecycle.state_from_outputs(self.config, self.outputs()))
        self.assertNotIn('applicationInfrastructure', saved)

    def test_existing_deployment_cannot_resume_or_teardown_with_another_capacity_profile(self):
        prod = {**self.config, 'capacityProfile': 'prod'}
        stg = {**self.config, 'capacityProfile': 'stg'}
        outputs = {**self.outputs(), 'capacityProfile': 'prod'}
        with self.assertRaisesRegex(lifecycle.DeploymentError, 'capacity profile'):
            lifecycle.state_from_outputs(stg, outputs)
        state = lifecycle.state_from_outputs(prod, outputs)
        path = self.paths.state / 'latest.json'
        lifecycle.protected_json(path, state)
        before = path.read_bytes()
        with self.assertRaises(lifecycle.DeploymentError):
            lifecycle._read_core_checkpoint(stg)
        with self.assertRaises(cleanup.CleanupError):
            cleanup._validate_state(stg, state)
        self.assertEqual(lifecycle._read_core_checkpoint(prod), state)
        self.assertEqual(path.read_bytes(), before)

    def test_normal_deployment_accepts_profile_change_and_preserves_managed_group_inventory(self):
        before = {**self.config, "capacityProfile": "dev"}
        current = {**self.config, "capacityProfile": "stg"}
        path = self.paths.state / "latest.json"
        previous = lifecycle.state_from_outputs(before, {**self.outputs(), "capacityProfile": "dev"})
        previous["applicationInfrastructure"] = self.inventory
        lifecycle.protected_json(path, previous)
        self.assertEqual(lifecycle._read_core_checkpoint(current, deploying=True), previous)
        self.assertEqual(lifecycle._read_application_infrastructure_checkpoint(current, deploying=True), self.inventory)
        with self.assertRaises(lifecycle.DeploymentError):
            lifecycle._read_application_infrastructure_checkpoint(current)
        result = lifecycle._save_deployment_state(current, {**self.outputs(), "capacityProfile": "stg"})
        self.assertEqual(result["capacityProfile"], "stg")
        self.assertEqual(result["applicationInfrastructure"], self.inventory)
        self.assertEqual(lifecycle._read_core_checkpoint(current), result)

    def test_state_conversion_remains_pure_and_save_failure_preserves_previous_checkpoint(self):
        previous = {**self.state, 'applicationInfrastructure': self.inventory}
        lifecycle.protected_json((self.paths.state / "latest.json"), previous)
        self.assertNotIn('applicationInfrastructure', lifecycle.state_from_outputs(self.config, self.outputs()))
        original = (self.paths.state / "latest.json").read_bytes()
        with mock.patch.object(lifecycle.os, 'replace', side_effect=OSError('fixture storage unavailable')):
            with self.assertRaises(OSError):
                lifecycle._save_deployment_state(self.config, self.outputs())
        self.assertEqual((self.paths.state / "latest.json").read_bytes(), original)
        self.assertEqual(list((self.paths.state / "latest.json").parent.glob('.core-*')), [])

    def test_postprovision_invalid_checkpoint_retains_state_clears_secret_inputs_and_skips_finishing(self):
        previous = {**self.state, 'applicationInfrastructure': [{}]}
        lifecycle.protected_json((self.paths.state / "latest.json"), previous)
        lifecycle.protected_json(self.paths.parameters, {'fixture': 'PRIVATE_INPUT'})
        original = (self.paths.state / "latest.json").read_bytes()
        outputs = self.outputs()
        response = self.core_completion_response(outputs)
        with mock.patch.object(lifecycle, 'run', side_effect=[{'CORE_DEPLOYMENT_NAME': 'rebuilt-core'}, response]), \
             mock.patch.object(lifecycle, 'ArmTransport'), \
             mock.patch.object(lifecycle, 'verify_apim_endpoint') as grpc:
            with self.assertRaises(lifecycle.DeploymentError):
                lifecycle.postprovision(self.config)
        grpc.assert_not_called()
        self.public_dns.assert_not_called()
        self.assertEqual((self.paths.state / "latest.json").read_bytes(), original)
        self.assertFalse(self.paths.parameters.exists())


if __name__ == "__main__":
    unittest.main()
