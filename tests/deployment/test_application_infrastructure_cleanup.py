"""Observe CAE infrastructure groups durably without deleting provider-owned groups."""
import copy
import unittest
from urllib.parse import urlsplit

from tests.support.cleanup_fixtures import CleanupFixture, FakeTransport, cleanup


class ApplicationInfrastructureCleanupTests(CleanupFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.environment_id = self.svc_rg + "/providers/Microsoft.App/managedEnvironments/cae-test-egakumi"
        self.subnet_prefix = (cleanup._rg_id(self.configuration, "nw")
                              + "/providers/Microsoft.Network/virtualNetworks/vnet-test-egakumi/subnets/")
        self.subnet_id = self.subnet_prefix + "PortalSubnet"
        self.managed_name = "ME-fixture-shared-applications"
        self.managed_group = "/subscriptions/" + self.configuration["subscriptionId"] + "/resourceGroups/" + self.managed_name
        self.inventory = [{"environmentId": self.environment_id, "resourceGroupId": self.managed_group}]

    def transport(self):
        return FakeTransport({
            self.environment_id: {
                "id": self.environment_id, "name": "cae-test-egakumi", "type": "Microsoft.App/managedEnvironments",
                "location": "japaneast", "tags": {"azd-product": "egakumi", "azd-env-name": "test"},
                "properties": {"provisioningState": "Succeeded", "infrastructureResourceGroup": self.managed_name,
                               "vnetConfiguration": {"infrastructureSubnetId": self.subnet_id}},
            },
            self.subnet_id: {"id": self.subnet_id, "properties": {"ipConfigurations": [], "serviceAssociationLinks": []}},
            self.managed_group: {"id": self.managed_group, "name": self.managed_name,
                                 "type": "Microsoft.Resources/resourceGroups", "location": "japaneast"},
        })

    def assert_no_managed_group_mutations(self, transport):
        self.assertFalse(any(call["id"].casefold().startswith(self.managed_group.casefold())
                             for call in transport.mutations()))

    def test_live_environment_infrastructure_is_checkpointed_before_any_delete_and_survives_retry(self):
        transport = self.transport()
        snapshots = []

        def checkpoint(inventory):
            self.assertEqual(transport.mutations(), [])
            snapshots.append(copy.deepcopy(inventory))

        result = self.pre(transport, checkpoint=checkpoint)
        self.assertEqual(snapshots, [self.inventory])
        self.assertEqual(result["portal"]["applicationInfrastructure"], self.inventory)
        self.assertNotIn(self.environment_id, transport.resources)
        self.assertIn(self.managed_group, transport.resources)
        self.assert_no_managed_group_mutations(transport)
        # Simulate the lifecycle's durable write followed by a new cleanup process.
        self.state["applicationInfrastructure"] = copy.deepcopy(snapshots[0])
        resumed = FakeTransport({self.managed_group: transport.resources[self.managed_group]})
        retry_snapshots = []
        retried = self.pre(resumed, checkpoint=lambda value: retry_snapshots.append(copy.deepcopy(value)))
        self.assertEqual(retry_snapshots, [self.inventory])
        self.assertEqual(retried["portal"]["applicationInfrastructure"], self.inventory)
        self.assertEqual(resumed.mutations(), [])

    def test_private_workloads_release_only_their_own_environments_and_subnets(self):
        self.configuration['network']['subnetPrefixes'].update(
            relay='192.0.2.0/26', index='192.0.2.64/27', pii='192.0.2.128/26')
        for role, group, suffix, network, kind, prefix in (
            ('index', self.monitor_rg, '-audit-index', 'AuditIndexSubnet', 'jobs', 'caj'),
            ('relay', self.svc_rg, '-audit', 'AuditRelaySubnet', 'containerApps', 'ca'),
            ('pii', self.svc_rg, '-pii', 'PiiMaskingSubnet', 'containerApps', 'ca'),
        ):
            with self.subTest(role=role):
                base = group + '/providers/Microsoft.App/'
                env = base + 'managedEnvironments/cae-test-egakumi' + suffix
                subnet = self.subnet_prefix + network
                child = base + kind + '/' + prefix + '-test-egakumi' + suffix
                tags = {'azd-product': 'egakumi', 'azd-env-name': 'test', 'module': 'monitor' if role == 'index' else 'svc'}
                resources = {
                    env: {'id': env, 'name': env.split('/')[-1], 'type': 'Microsoft.App/managedEnvironments',
                          'location': 'japaneast', 'tags': tags, 'properties': {
                              'infrastructureResourceGroup': self.managed_name, 'vnetConfiguration': {'infrastructureSubnetId': subnet}}},
                    subnet: {'id': subnet, 'properties': {}},
                    child: {'id': child, 'name': child.split('/')[-1], 'type': 'Microsoft.App/' + kind,
                            'location': 'japaneast', 'tags': tags, 'properties': {'environmentId': env}},
                }
                transport = FakeTransport(resources)
                targets = cleanup._private_environment_preflight(self.configuration, self.state, transport, role=role)
                self.assertEqual(targets['applicationInfrastructure'], [
                    {'environmentId': env, 'resourceGroupId': self.managed_group}])
                self.assertEqual(targets['subnetId'], subnet)
                transport.resources[child]['properties']['environmentId'] = self.environment_id
                code = 'pii-environment-mismatch' if role == 'pii' else 'audit-environment-mismatch'
                self.assert_code(code, lambda: cleanup._private_environment_preflight(
                    self.configuration, self.state, transport, role=role))
                self.assertEqual(transport.mutations(), [])
                transport.resources[child]['properties']['environmentId'] = env
                cleanup._delete_private_environment(self.configuration, targets, transport,
                                                  max_checks=2, wait_seconds=0, sleep=lambda _: None)
                self.assertEqual([entry['id'] for entry in transport.mutations()], [child, env])

    def test_cleanup_of_longest_audit_stem_shortens_only_the_job_name(self):
        stem = 'test-abcdefghijkl'
        config = copy.deepcopy(self.configuration)
        config.update(resourceStem=stem, productName='abcdefghijkl')
        config['resourceGroupNames'] = {key: f'rg-{stem}-{key}' for key in config['resourceGroupNames']}
        config['network']['subnetPrefixes'].update(relay='192.0.2.0/27', index='192.0.2.32/27')
        base = cleanup._rg_id(config, 'monitor') + '/providers/Microsoft.App/'
        targets = cleanup._private_environment_preflight(config, {}, FakeTransport({}), role='index')
        self.assertEqual(targets['childId'], base + f'jobs/caj-{stem}-index')
        self.assertEqual(targets['environmentId'], base + f'managedEnvironments/cae-{stem}-audit-index')

    def test_firewall_ca_jobs_and_environment_release_the_owned_subnet_and_managed_group(self):
        ca_environment_id = self.environment_id + "-firewall-ca"
        ca_subnet_id = self.subnet_prefix + "FirewallCaJobSubnet"
        ca_managed_group = self.managed_group + "-firewall-ca"
        inventory = [{"environmentId": ca_environment_id, "resourceGroupId": ca_managed_group}]
        tags = {"azd-product": "egakumi", "azd-env-name": "test", "purpose": "firewall-tls-inspection-ca"}
        jobs = [self.svc_rg + "/providers/Microsoft.App/jobs/caj-test-egakumi-ca-" + mode
                for mode in ("bootstrap", "scheduler", "issuer", "applier")]
        resources = {
            ca_environment_id: {"id": ca_environment_id, "name": "cae-test-egakumi-firewall-ca",
                "type": "Microsoft.App/managedEnvironments", "location": "japaneast", "tags": tags,
                "properties": {"provisioningState": "Succeeded", "infrastructureResourceGroup": ca_managed_group.split("/")[-1],
                               "vnetConfiguration": {"infrastructureSubnetId": ca_subnet_id}}},
            ca_subnet_id: {"id": ca_subnet_id, "properties": {"ipConfigurations": []}},
            ca_managed_group: {"id": ca_managed_group},
            **{job: {"id": job, "name": job.split("/")[-1], "type": "Microsoft.App/jobs", "location": "japaneast",
                     "tags": tags, "properties": {"environmentId": ca_environment_id}} for job in jobs},
        }
        for resource_id in (ca_environment_id, jobs[0]):
            with self.subTest(resource_id=resource_id):
                foreign = FakeTransport(resources)
                foreign.resources[resource_id]["tags"] = {**tags, "purpose": "another-purpose"}
                with self.assertRaises(cleanup.CleanupError):
                    self.pre(foreign)
                self.assertEqual(foreign.mutations(), [])
        transport = FakeTransport(resources)
        snapshots = []

        def checkpoint(items):
            self.assertEqual(transport.mutations(), [])
            snapshots.append(items)

        def provider_cleanup(_):
            self.assertNotIn(ca_environment_id, transport.resources)
            transport.resources.pop(ca_managed_group, None)

        result = self.pre(transport, checkpoint=checkpoint, sleep=provider_cleanup)
        self.assertEqual(snapshots, [inventory])
        self.assertEqual([call["id"] for call in transport.mutations()], [*jobs, ca_environment_id])
        self.assertEqual(result["firewallCaEnvironment"]["subnet"]["resourceId"], ca_subnet_id)
        self.assertEqual(result["firewallCaEnvironment"]["subnet"]["status"], "released")
        self.assertEqual(sum(call["id"] == ca_managed_group for call in transport.calls), 2)
        self.state["applicationInfrastructure"] = inventory
        resumed = FakeTransport({ca_managed_group: {"id": ca_managed_group}})
        self.assert_code("cleanup-pending", lambda: self.pre(resumed))
        self.assertEqual(resumed.mutations(), [])

    def test_broker_app_and_its_dedicated_environment_release_both_owned_subnets(self):
        transport = self.transport()
        broker_environment_id = self.environment_id + "-broker"
        broker_subnet_id = self.subnet_prefix + "CredentialBrokerSubnet"
        broker_managed_group = self.managed_group + "-broker"
        broker_environment = copy.deepcopy(transport.resources[self.environment_id])
        broker_environment.update(id=broker_environment_id, name=broker_environment_id.rsplit("/", 1)[-1])
        broker_environment["properties"]["infrastructureResourceGroup"] = broker_managed_group.rsplit("/", 1)[-1]
        broker_environment["properties"]["vnetConfiguration"] = {
            "infrastructureSubnetId": broker_subnet_id, "internal": True,
        }
        transport.resources[broker_environment_id] = broker_environment
        transport.resources[broker_subnet_id] = {"id": broker_subnet_id, "properties": {}}
        self.state["outputs"]["brokerPlatform"] = {
            "environmentName": broker_environment["name"], "environmentId": broker_environment_id,
            "infrastructureSubnetId": broker_subnet_id,
        }
        broker_id = self.svc_rg + "/providers/Microsoft.App/containerApps/" + cleanup.resource_names(self.configuration)["application"]
        transport.resources[broker_id] = {
            "id": broker_id, "name": broker_id.rsplit("/", 1)[-1], "type": "Microsoft.App/containerApps",
            "location": broker_environment["location"], "tags": broker_environment["tags"],
            "properties": {"managedEnvironmentId": self.environment_id, "provisioningState": "Succeeded"},
        }
        with self.assertRaises(cleanup.CleanupError):
            self.pre(transport)
        self.assertFalse(transport.mutations())
        transport.resources[broker_id]["properties"]["managedEnvironmentId"] = broker_environment_id
        inventories = []
        result = self.pre(transport, checkpoint=inventories.append)
        deletes = [call["id"] for call in transport.mutations()]
        self.assertLess(deletes.index(broker_id), deletes.index(broker_environment_id))
        self.assertEqual(result["portal"]["subnet"]["status"], "released")
        self.assertEqual(result["portal"]["brokerEnvironment"]["subnet"]["status"], "released")
        self.assertEqual(inventories, [[*self.inventory, {
            "environmentId": broker_environment_id, "resourceGroupId": broker_managed_group,
        }]])

    def test_checkpoint_failure_stops_before_any_resource_mutation(self):
        transport = self.transport()
        calls = []

        def cannot_save(inventory):
            calls.append(copy.deepcopy(inventory))
            raise RuntimeError("checkpoint failed")

        with self.assertRaises(RuntimeError):
            self.pre(transport, checkpoint=cannot_save)
        self.assertEqual(calls, [self.inventory])
        self.assertEqual(transport.mutations(), [])
        self.assertIn(self.environment_id, transport.resources)

    def test_locked_retention_is_checked_before_checkpoint_and_all_mutations(self):
        transport = self.transport()
        transport.resources[self.policy_ids[0]] = self.policy(self.policy_ids[0], mode="Locked")
        snapshots = []
        with self.assertRaises(cleanup.CleanupError) as raised:
            self.pre(transport, checkpoint=snapshots.append)
        self.assertEqual(raised.exception.code, "locked-retention")
        self.assertEqual(snapshots, [])
        self.assertEqual(transport.mutations(), [])

    def test_retained_evidence_from_a_previous_deployment_blocks_cleanup(self):
        transport = self.transport()
        self.state["outputs"]["auditEvidence"] = {"environmentId": self.environment_id + "-audit"}
        with self.assertRaises(cleanup.CleanupError) as raised:
            self.pre(transport)
        self.assertEqual(raised.exception.code, "prior-audit-deployment")
        self.assertEqual(transport.mutations(), [])

    def test_foreign_environment_is_rejected_before_checkpoint(self):
        transport = self.transport()
        transport.resources[self.environment_id]["tags"]["azd-env-name"] = "foreign"
        snapshots = []
        with self.assertRaises(cleanup.CleanupError):
            self.pre(transport, checkpoint=snapshots.append)
        self.assertEqual(snapshots, [])
        self.assertEqual(transport.mutations(), [])

    def test_pending_recorded_group_blocks_completion_before_any_soft_delete_purge(self):
        self.state["applicationInfrastructure"] = copy.deepcopy(self.inventory)
        tombstones = self.tombstones()
        transport = FakeTransport({self.managed_group: {"id": self.managed_group}, **tombstones})
        with self.assertRaises(cleanup.CleanupError) as raised:
            self.post(transport)
        self.assertEqual(raised.exception.code, "application-infrastructure-remains")
        self.assertEqual(sum(call["id"] == self.managed_group for call in transport.calls), 2)
        self.assertFalse(any(call["id"] in tombstones for call in transport.calls))
        self.assertEqual(transport.mutations(), [])

    def test_postdown_waits_for_the_exact_recorded_group_404_without_deleting_it(self):
        self.state["applicationInfrastructure"] = copy.deepcopy(self.inventory)
        unrelated = self.managed_group + "-unrelated"
        transport = FakeTransport({self.managed_group: {"id": self.managed_group}, unrelated: {"id": unrelated}})
        original_request = transport.request
        reads = []

        def provider_finishes_deletion(method, path, *, body=None, headers=None):
            if method == "GET" and urlsplit(path).path == self.managed_group:
                reads.append(path)
                if len(reads) == 2:
                    transport.resources.pop(self.managed_group)
            return original_request(method, path, body=body, headers=headers)

        transport.request = provider_finishes_deletion
        result = self.post(transport)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["applicationInfrastructure"], [
            {**self.inventory[0], "status": "absent", "httpStatus": 404},
        ])
        self.assertEqual(len(reads), 2)
        self.assertFalse(any(call["id"] == unrelated for call in transport.calls))
        self.assertEqual(transport.mutations(), [])

    def test_recorded_group_already_404_is_idempotent(self):
        self.state["applicationInfrastructure"] = copy.deepcopy(self.inventory)
        transport = FakeTransport()
        result = self.post(transport)
        self.assertEqual(result["applicationInfrastructure"], [
            {**self.inventory[0], "status": "absent", "httpStatus": 404},
        ])
        self.assertEqual(sum(call["id"] == self.managed_group for call in transport.calls), 1)
        self.assertEqual(transport.mutations(), [])

    def test_changed_infrastructure_group_after_checkpoint_stops_and_retry_records_both_groups(self):
        transport = self.transport()
        replacement_name = "ME-replacement-applications"
        replacement_group = self.managed_group.rsplit("/", 1)[0] + "/" + replacement_name
        snapshots = []

        def concurrent_environment_replacement(inventory):
            snapshots.append(copy.deepcopy(inventory))
            transport.resources[self.environment_id]["properties"]["infrastructureResourceGroup"] = replacement_name

        with self.assertRaises(cleanup.CleanupError) as raised:
            self.pre(transport, checkpoint=concurrent_environment_replacement)
        self.assertEqual(raised.exception.code, "application-infrastructure-changed")
        self.assertEqual(snapshots, [self.inventory])
        self.assertEqual(transport.mutations(), [])
        self.assertIn(self.environment_id, transport.resources)
        self.state["applicationInfrastructure"] = snapshots[0]
        retry_snapshots = []
        result = self.pre(transport, checkpoint=lambda value: retry_snapshots.append(copy.deepcopy(value)))
        expected_groups = {self.managed_group, replacement_group}
        self.assertEqual({item["resourceGroupId"] for item in retry_snapshots[0]}, expected_groups)
        self.assertEqual({item["resourceGroupId"] for item in result["portal"]["applicationInfrastructure"]}, expected_groups)
        self.assert_no_managed_group_mutations(transport)

    def test_group_first_published_after_checkpoint_is_not_lost_during_environment_deletion(self):
        transport = self.transport()
        transport.resources[self.environment_id]["properties"].pop("infrastructureResourceGroup")
        snapshots = []

        def provider_finishes_provisioning(inventory):
            snapshots.append(copy.deepcopy(inventory))
            transport.resources[self.environment_id]["properties"]["infrastructureResourceGroup"] = self.managed_name

        with self.assertRaises(cleanup.CleanupError) as raised:
            self.pre(transport, checkpoint=provider_finishes_provisioning)
        self.assertEqual(raised.exception.code, "application-infrastructure-changed")
        self.assertEqual(snapshots, [[]])
        self.assertEqual(transport.mutations(), [])
        self.assertIn(self.environment_id, transport.resources)

    def test_invalid_recorded_inventory_is_rejected_before_mutation(self):
        foreign_subscription = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        invalid = [None, {}, "PRIVATE_SENTINEL", [None], [{}],
                   [{"environmentId": self.environment_id + "-foreign", "resourceGroupId": self.managed_group}]]
        for group in (self.managed_group.replace(self.configuration["subscriptionId"], foreign_subscription),
                      self.managed_group + "/providers/Microsoft.Network/loadBalancers/foreign",
                      self.managed_group + "?api-version=PRIVATE_SENTINEL", self.managed_group + "#PRIVATE_SENTINEL",
                      self.managed_group.replace(self.managed_name, ".."),
                      "https://management.azure.com" + self.managed_group,
                      *[form for kind in ("id", "nw", "monitor", "svc", "maint")
                        for group in [cleanup._rg_id(self.configuration, kind)]
                        for form in (group, group + "/", "/" + group)]):
            invalid.append([{"environmentId": self.environment_id, "resourceGroupId": group}])
        for inventory in invalid:
            for phase in ("pre", "post"):
                with self.subTest(inventory=inventory, phase=phase):
                    self.state["applicationInfrastructure"] = inventory
                    transport = FakeTransport()
                    with self.assertRaises(cleanup.CleanupError) as raised:
                        (self.pre if phase == "pre" else self.post)(transport)
                    self.assertEqual(raised.exception.code, "application-infrastructure-state-mismatch")
                    self.assertNotIn("PRIVATE_SENTINEL", str(raised.exception))
                    self.assertEqual(transport.mutations(), [])

    def test_invalid_live_group_name_is_not_checkpointed_or_used_for_deletion(self):
        invalid_names = [self.configuration["resourceGroupNames"]["svc"], "../foreign", "foreign/child",
                         "https://outside.invalid/PRIVATE_SENTINEL", "name?PRIVATE_SENTINEL", "name#PRIVATE_SENTINEL"]
        for name in invalid_names:
            with self.subTest(name=name):
                transport = self.transport()
                transport.resources[self.environment_id]["properties"]["infrastructureResourceGroup"] = name
                snapshots = []
                with self.assertRaises(cleanup.CleanupError) as raised:
                    self.pre(transport, checkpoint=snapshots.append)
                self.assertEqual(raised.exception.code, "application-infrastructure-state-mismatch")
                self.assertNotIn("PRIVATE_SENTINEL", str(raised.exception))
                self.assertEqual(snapshots, [])
                self.assertEqual(transport.mutations(), [])


if __name__ == "__main__":
    unittest.main()
