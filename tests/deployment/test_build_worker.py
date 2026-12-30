"""短命VMの用途別データ権限と中断した配備の回収を確認する。"""

import base64
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from scripts.deployment.helpers import build_worker
from tests.deployment.test_credential_broker_initial_deployment import fixture
from tests.support.build_worker_fixtures import BuildArm, PRINCIPAL


class BuildWorkerTests(unittest.TestCase):
    def setUp(self):
        self.config, _ = fixture()
        self.transport = BuildArm(self.config, {'registryId': ''}, '', '')
        self.saved = []

    def worker(self, purpose, **kwargs):
        return build_worker.worker_session(self.config, self.transport, purpose,
                                           save=self.saved.append, sleep=lambda _: None,
                                           create_key=lambda _: 'synthetic-public-key', **kwargs)

    def test_each_build_has_its_own_repository_and_observes_isolation_before_grant(self):
        repositories = {'certificate-jobs', 'credential-broker', 'portal',
                        'gateway-audit-relay', 'gateway-audit-index', 'pii-relay'}
        self.assertEqual(build_worker.PURPOSES - {build_worker.RECEIPT}, repositories)
        ids = set()
        for repository in sorted(repositories):
            with self.subTest(repository=repository), self.worker(repository) as worker:
                ids.add(worker.vm_id)
                self.assertEqual(worker.name, f"vm-{self.config['resourceStem']}-build-{worker.attempt[:16]}")
                self.assertNotIn(worker.role_id, self.transport.present)
                build_worker.grant_push_role(worker, self.transport, sleep=lambda _: None)
                role = self.transport.resources[worker.role_id]['properties']
                self.assertEqual(role['principalId'], PRINCIPAL)
                self.assertTrue(role['roleDefinitionId'].endswith('/' + build_worker.ACR_WRITER))
                self.assertEqual(role['scope'], worker.scope)
                self.assertIn(f"StringEqualsIgnoreCase '{repository}'", role['condition'])
                self.assertEqual(role['condition'].count('StringEqualsIgnoreCase'), 1)
                self.assertIn('metadata/write', role['condition'])
                for resource_id in (worker.vm_id, worker.nic_id, worker.disk_id):
                    tags = self.transport.resources[resource_id]['tags']
                    self.assertEqual(tags['module'], 'maint')
                    self.assertEqual(tags['deployment'], 'script')
                    self.assertEqual(tags['azd-env-name'], self.config['environmentName'])
                    self.assertEqual(tags['azd-product'], self.config['productName'])
                    self.assertNotIn('environment', tags)
                    self.assertNotIn('product', tags)
                vm = self.transport.resources[worker.vm_id]['properties']
                identity = self.transport.resources[worker.vm_id]['identity']
                self.assertEqual(identity['type'], 'UserAssigned')
                self.assertEqual(set(identity['userAssignedIdentities']), {worker.identity_id})
                self.assertEqual(self.transport.resources[worker.identity_id]['tags']['module'], 'id')
                self.assertEqual(role['principalId'], identity['userAssignedIdentities'][worker.identity_id]['principalId'])
                self.assertEqual(vm['storageProfile']['diskControllerType'], 'NVMe')
                self.assertTrue(vm['securityProfile']['encryptionAtHost'])
                self.assertTrue(self.transport.resources[worker.nic_id]['properties']['enableAcceleratedNetworking'])
                cloud_init = base64.b64decode(vm['osProfile']['customData']).decode()
                self.assertIn('mask, --now, ssh.socket, ssh.service', cloud_init)
                self.assertIn('OnCalendar=' + worker.expiry.strftime('%Y-%m-%d %H:%M:%S UTC'), cloud_init)
                calls = [(method, path.split('?', 1)[0]) for method, path, _ in self.transport.calls]
                self.assertLess(calls.index(('PUT', worker.identity_id)), calls.index(('PUT', worker.vm_id)))
                self.assertLess(calls.index(('GET', worker.vm_id + '/runCommands/verify-isolation')),
                                calls.index(('PUT', worker.role_id)))
            self.assertEqual(self.transport.present, set())
            self.assertTrue(self.saved[-1]['temporaryResourcesRemoved'])
            self.assertEqual(self.saved[-1]['workerIdentityId'], worker.identity_id)
            calls = [(method, path.split('?', 1)[0]) for method, path, _ in self.transport.calls]
            self.assertLess(calls.index(('DELETE', worker.role_id)), calls.index(('DELETE', worker.vm_id)))
            self.assertLess(calls.index(('DELETE', worker.vm_id)), calls.index(('DELETE', worker.identity_id)))
        self.assertEqual(len(ids), len(repositories))

    def test_receipt_role_can_read_only_one_blob_during_the_worker_window(self):
        with self.worker(build_worker.RECEIPT, blob_attempt='a' * 32) as worker:
            self.assertEqual(worker.name, f"vm-{self.config['resourceStem']}-receipt-{worker.attempt[:16]}")
            role = self.transport.resources[worker.role_id]['properties']
            self.assertTrue(role['roleDefinitionId'].endswith('/' + build_worker.BLOB_READER))
            self.assertTrue(role['scope'].endswith('/blobServices/default/containers/certificate-jobs'))
            self.assertIn("StringEquals 'receipts/" + 'a' * 32 + ".json'", role['condition'])
            self.assertIn("!(SubOperationMatches{'Blob.List'})", role['condition'])
            self.assertIn('@Environment[UtcNow] DateTimeLessThan', role['condition'])
        self.assertEqual(self.transport.present, set())

    def test_hostnames_fit_and_recovery_inventory_distinguishes_both_worker_kinds(self):
        config = {**self.config, 'resourceStem': 'test-' + 'a' * 12}
        expiry = datetime.now(timezone.utc)
        build = build_worker.Worker(config, 'portal', 'b' * 32, expiry)
        receipt = build_worker.Worker(config, build_worker.RECEIPT, 'c' * 32, expiry, 'd' * 32)
        self.assertEqual(len(build.name), 43)
        self.assertEqual(len(receipt.name), 45)
        for worker, kind in ((build, 'build'), (receipt, 'receipt')):
            vm = build_worker._vm(worker, 'synthetic-public-key')
            self.assertEqual(vm['properties']['osProfile']['computerName'], worker.name)
            nic_name = f"nic-{config['resourceStem']}-{kind}-{worker.attempt[:16]}"
            self.assertTrue(worker.nic_id.endswith('/networkInterfaces/' + nic_name))
            interface, = vm['properties']['networkProfile']['networkInterfaces']
            self.assertEqual(interface['id'], worker.nic_id)
            self.assertTrue(worker.disk_id.endswith('/' + worker.name + '-os'))

        with self.worker('portal'), self.worker(build_worker.RECEIPT, blob_attempt='a' * 32):
            self.assertEqual(build_worker.recover_workers(self.config, self.transport),
                             {'active': 2, 'removed': 0})
        self.assertFalse(self.transport.present)

    def test_isolation_failure_never_grants_data_access(self):
        self.transport.isolation_failed = True
        with self.assertRaisesRegex(ValueError, 'isolation'):
            with self.worker('portal'):
                self.fail('An unverified worker was allowed to run')
        self.assertFalse(any(method == 'PUT' and '/roleAssignments/' in path for method, path, _ in self.transport.calls))
        self.assertEqual(self.transport.present, set())

    def test_failed_revocation_stops_compute_and_cloud_inventory_recovers_expired_worker(self):
        self.transport.cleanup_failed = True
        with self.assertRaisesRegex(ValueError, 'cleanup did not finish'):
            with self.worker('portal') as worker:
                build_worker.grant_push_role(worker, self.transport, sleep=lambda _: None)
        self.assertIn(worker.role_id, self.transport.present)
        self.assertIn(worker.nic_id, self.transport.present)
        self.assertFalse(self.saved[-1]['temporaryResourcesRemoved'])
        self.assertTrue(any(method == 'POST' and path.startswith(worker.vm_id + '/deallocate?')
                            for method, path, _ in self.transport.calls))
        self.assertEqual(build_worker.recover_workers(self.config, self.transport), {'active': 1, 'removed': 0})

        # A different deployment workstation only has ARM state. Simulate that
        # the worker deadline passed using consistent cloud ownership tags.
        expired = build_worker.Worker(self.config, worker.purpose, worker.attempt,
                                     datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=1))
        for resource_id in (worker.vm_id, worker.nic_id, worker.disk_id):
            self.transport.resources[resource_id]['tags'].update(expired.tags)
        self.transport.resources[worker.identity_id]['tags'].update(expired.identity_tags)
        self.transport.resources[worker.nic_id]['tags']['egakumi-worker-principal'] = PRINCIPAL
        self.transport.cleanup_failed = False
        self.assertEqual(build_worker.recover_workers(self.config, self.transport, sleep=lambda _: None),
                         {'active': 0, 'removed': 1})
        self.assertEqual(self.transport.present, set())

    def test_cloud_inventory_recovers_a_tagged_disk_after_vm_and_nic_are_gone(self):
        self.transport.disk_cleanup_failed = True
        with self.assertRaisesRegex(ValueError, 'cleanup did not finish'):
            with self.worker('portal') as worker:
                pass
        self.assertEqual(self.transport.present, {worker.disk_id, worker.identity_id})
        unrelated = worker.disk_id + '-other'
        self.transport.resources[unrelated] = {'id': unrelated, 'name': worker.name + '-other'}
        self.transport.disk_cleanup_failed = False
        self.assertEqual(build_worker.recover_workers(self.config, self.transport, stop_active=True, sleep=lambda _: None),
                         {'active': 0, 'removed': 1})
        self.assertEqual(self.transport.present, {unrelated})

    def test_cloud_inventory_recovers_an_expired_nic_without_a_vm(self):
        expiry = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=1)
        subnet = build_worker.subnet_resource_id(self.config, 'build')
        for purpose, blob in (('portal', ''), (build_worker.RECEIPT, 'b' * 32)):
            with self.subTest(purpose=purpose), patch.dict(self.transport.resources):
                worker = build_worker.Worker(self.config, purpose, 'a' * 32, expiry, blob)
                other = worker.nic_id + '-unmarked'
                self.transport.request('PUT', worker.nic_id + '?api-version=' + build_worker.NETWORK_API, {
                    'tags': worker.tags,
                    'properties': {'ipConfigurations': [{'properties': {'subnet': {'id': subnet}}}]},
                })
                self.transport.resources[other] = {'id': other, 'name': other.rsplit('/', 1)[1]}
                self.assertEqual(build_worker.recover_workers(self.config, self.transport, sleep=lambda _: None),
                                 {'active': 0, 'removed': 1})
                self.assertEqual(self.transport.present, {other})

    def test_cloud_inventory_recovers_an_expired_identity_without_a_vm(self):
        expiry = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=1)
        worker = build_worker.Worker(self.config, 'portal', 'a' * 32, expiry)
        other = worker.identity_id + '-unmarked'
        self.transport.request('PUT', worker.identity_id + '?api-version=' + build_worker.IDENTITY_API,
                               {'location': self.config['location'], 'tags': worker.identity_tags})
        self.transport.resources[other] = {'id': other, 'name': other.rsplit('/', 1)[1]}
        self.assertEqual(build_worker.recover_workers(self.config, self.transport, sleep=lambda _: None),
                         {'active': 0, 'removed': 1})
        self.assertEqual(self.transport.present, {other})

    def test_cleanup_records_operation_and_revocation_failures_without_external_text(self):
        self.transport.cleanup_failed = True
        with self.assertRaisesRegex(ValueError, 'revoke-role-assignment.*run-worker-task') as raised:
            with self.worker('portal') as worker:
                build_worker.grant_push_role(worker, self.transport, sleep=lambda _: None)
                raise ValueError('sensitive simulated output')
        self.assertNotIn('sensitive simulated output', str(raised.exception))
        self.assertFalse(self.saved[-1]['temporaryResourcesRemoved'])
        self.assertEqual(self.saved[-1]['workerOperationFailure'],
                         {'phase': 'run-worker-task', 'code': 'unverified-worker-state'})
        self.assertEqual(self.saved[-1]['workerCleanupFailure'],
                         {'phase': 'revoke-role-assignment', 'code': 'azure-operation', 'httpStatus': 403})
        self.assertIn(worker.identity_id, self.transport.present)

    def test_extra_identity_blocks_both_grants_and_is_never_deleted_by_worker_cleanup(self):
        extra = '/synthetic/unrelated-identity'
        self.transport.resources[extra] = {'id': extra}
        ensure_isolation = build_worker._ready

        def add_extra_identity(worker, transport, *, sleep):
            ensure_isolation(worker, transport, sleep=sleep)
            transport.resources[worker.vm_id]['identity']['userAssignedIdentities'][extra] = {}

        with patch.object(build_worker, '_ready', side_effect=add_extra_identity):
            with self.assertRaisesRegex(ValueError, 'unexpected disks, interfaces, or identity'):
                with self.worker('portal') as worker:
                    build_worker.grant_push_role(worker, self.transport, sleep=lambda _: None)
            with self.assertRaisesRegex(ValueError, 'unexpected disks, interfaces, or identity'):
                with self.worker(build_worker.RECEIPT, blob_attempt='a' * 32):
                    self.fail('A VM with a second identity was allowed to read a receipt')
        self.assertEqual(self.transport.present, {extra})
        self.assertFalse(any(method == 'PUT' and '/roleAssignments/' in path
                             for method, path, _ in self.transport.calls))


if __name__ == '__main__':
    unittest.main()
