"""Exercise SQL bootstrap and recovery against a deterministic ARM double."""

import copy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import UUID

from deployment.helpers import sql_bootstrap
from deployment.arm_response import DeploymentError


SUBSCRIPTION = str(UUID(int=1, version=4))
TENANT = str(UUID(int=2, version=4))
DBA = str(UUID(int=3, version=4))
JOB_IDENTITY = str(UUID(int=4, version=4))
FOREIGN_IDENTITY = str(UUID(int=5, version=4))
SCHEMA_IDENTITIES = {'credentials': str(UUID(int=6, version=4)), 'portal': str(UUID(int=7, version=4))}
DATABASES = {'credentials': str(UUID(int=8, version=4)), 'portal': str(UUID(int=9, version=4))}
CONFIG = {'subscriptionId': SUBSCRIPTION, 'tenantId': TENANT, 'resourceStem': 'test-fixture',
          'resourceGroupNames': {'svc': 'rg-test-fixture-svc'}, 'location': 'japaneast',
          'productName': 'fixture', 'environmentName': 'test',
          'tags': {'product': 'fixture', 'environment': 'test'},
          'sqlAdministration': {'entraDbaGroupId': DBA, 'entraDbaGroupName': 'Fixture DBA Group'}}
PULL_IDENTITY = (f'/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-test-fixture-id/providers/'
                 'Microsoft.ManagedIdentity/userAssignedIdentities/id-test-fixture-cert-pull')
SQL_HOSTNAME = '.'.join(('sql-test-fixture', sql_bootstrap.SQL_DNS_SUFFIX))
DIGEST = 'sha256:' + 'a' * 64


class Azure:
    """Store deployment receipts, job state and SQL authority across calls."""

    def __init__(self, *, worker_result='Succeeded'):
        self.scope = sql_bootstrap.Scope.from_config(CONFIG)
        self.receipt = self.job = self.execution_status = None
        self.principal = DBA
        self.worker_result = worker_result
        self.events = []

    def install_job(self, body):
        self.job = copy.deepcopy(body)
        self.job['id'] = self.scope.job
        self.job['identity'].update(principalId=JOB_IDENTITY, tenantId=TENANT)
        self.job['properties']['provisioningState'] = 'Succeeded'

    def _read(self, identifier):
        if identifier == self.scope.server:
            return {'id': identifier, 'properties': {
                'fullyQualifiedDomainName': SQL_HOSTNAME,
                'publicNetworkAccess': 'Disabled',
                'administrators': {'sid': self.principal, 'tenantId': TENANT,
                                   'principalType': 'Group' if self.principal == DBA else 'Application',
                                   'azureADOnlyAuthentication': True},
            }}
        if identifier == self.scope.job:
            return self.job
        if identifier == self.scope.deployment:
            return None if self.receipt is None else {'id': identifier, 'properties': {
                'provisioningState': 'Succeeded', 'outputs': {'sqlBootstrap': {'value': self.receipt}},
            }}
        if identifier == self.scope.job + '/executions':
            return {'value': [] if self.execution_status is None else [{
                'name': 'fixture-execution', 'id': identifier + '/fixture-execution',
                'properties': {'status': self.execution_status},
            }]}
        raise AssertionError('Unexpected ARM read')

    def request(self, method, uri, body=None, **kwargs):
        identifier = uri.partition('?')[0]
        if method == 'POST' and uri == self.scope.lease_path(CONFIG):
            return {'statusCode': 200, 'body': {'leaseId': body.get('proposedLeaseId') or body.get('leaseId')}}
        if method == 'GET':
            value = self._read(identifier)
            return {'statusCode': 404 if value is None else 200, 'body': copy.deepcopy(value)}
        if method == 'PUT' and identifier == self.scope.deployment:
            self.receipt = copy.deepcopy(body['properties']['template']['outputs']['sqlBootstrap']['value'])
            self.events.append(('receipt', self.receipt['phase'], self.receipt['principal']))
        elif method == 'PUT' and identifier == self.scope.job:
            self.install_job(body)
            self.events.append(('job', 'created'))
        elif method == 'PUT' and identifier == self.scope.server + '/administrators/ActiveDirectory':
            self.principal = body['properties']['sid']
            self.events.append(('admin', self.principal))
        elif method == 'POST' and identifier == self.scope.job + '/start':
            if self.principal != JOB_IDENTITY or self.receipt['principal'] != JOB_IDENTITY:
                raise AssertionError('The temporary authority must be recorded and observed before starting')
            self.execution_status = self.worker_result
            self.events.append(('execution', 'started'))
        elif method == 'POST' and identifier == self.scope.job + '/executions/fixture-execution/stop':
            self.execution_status = 'Stopped'
            self.events.append(('execution', 'stopped'))
        elif method == 'DELETE' and identifier == self.scope.job:
            if self.principal != DBA:
                raise AssertionError('Removing the Job must follow restoration of DBA authority')
            self.job = None
            self.events.append(('job', 'deleted'))
        else:
            raise AssertionError('Unexpected ARM mutation')
        return {'statusCode': 200, 'body': {}}


class SqlBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.checkpoints = []
        self.workspace = SimpleNamespace(state=Path('fixture-state'), checked=lambda path: path)
        patches = (
            mock.patch.object(sql_bootstrap, '_targets', return_value=(
                SCHEMA_IDENTITIES, DATABASES, 'acrtestfixture', PULL_IDENTITY)),
            mock.patch.object(sql_bootstrap, '_build', return_value=DIGEST),
            mock.patch.object(sql_bootstrap.time, 'time', return_value=1000),
            mock.patch.object(sql_bootstrap.time, 'sleep', side_effect=AssertionError('Unexpected ARM polling')),
        )
        for item in patches:
            self.addCleanup(item.stop)
        self.targets, self.build, _, _ = (item.start() for item in patches)

    def save(self, path, record):
        self.assertEqual(path, self.workspace.state / 'sql-bootstrap.json')
        self.checkpoints.append(copy.deepcopy(record))

    def complete(self, azure):
        return sql_bootstrap.complete(CONFIG, {}, azure, self.workspace, self.save)

    def interrupted(self, azure, *, principal=JOB_IDENTITY, phase='pending'):
        scope = azure.scope
        azure.receipt = {'version': 1, 'phase': phase, 'tenant': TENANT, 'server': scope.server, 'dba': DBA,
                         'attempt': 'a' * 32, 'deadline': 1010, 'principal': JOB_IDENTITY,
                         'databases': DATABASES, 'schemaIdentities': SCHEMA_IDENTITIES}
        azure.principal = principal
        azure.execution_status = 'Running'
        azure.install_job(sql_bootstrap._job_body(CONFIG, scope, azure.receipt, SCHEMA_IDENTITIES,
                                                  'acrtestfixture', PULL_IDENTITY, DIGEST))

    def test_failed_worker_restores_dba_and_removes_job_and_its_identity(self):
        azure = Azure(worker_result='Failed')
        with self.assertRaisesRegex(ValueError, 'SQL bootstrap job failed'):
            self.complete(azure)
        self.assertEqual(azure.events, [
            ('receipt', 'pending', None), ('job', 'created'), ('receipt', 'pending', JOB_IDENTITY),
            ('admin', JOB_IDENTITY), ('execution', 'started'), ('admin', DBA), ('job', 'deleted'),
            ('receipt', 'recovered', JOB_IDENTITY),
        ])
        self.assertEqual(azure.principal, DBA)
        self.assertIsNone(azure.job)
        self.assertTrue(azure.receipt['dbaRestored'])
        self.assertTrue(azure.receipt['jobAndIdentityRemoved'])

    def test_success_is_verified_and_reapply_does_not_elevate_again(self):
        azure = Azure()
        result = self.complete(azure)
        self.assertEqual(result['phase'], 'complete')
        self.assertEqual(result['schemaIdentities'], SCHEMA_IDENTITIES)
        self.assertEqual(result['databases'], DATABASES)
        self.assertEqual(azure.principal, DBA)
        self.assertIsNone(azure.job)
        self.assertEqual(azure.events[-4:], [('receipt', 'executed', JOB_IDENTITY), ('admin', DBA),
                                              ('job', 'deleted'), ('receipt', 'complete', JOB_IDENTITY)])
        azure.events.clear()
        self.assertEqual(self.complete(azure), result)
        self.assertEqual(azure.events, [])
        self.build.assert_called_once()

    def test_lost_administrator_response_is_reconciled_without_a_second_grant(self):
        azure = Azure()
        send = azure.request

        def response(method, path, body=None, **kwargs):
            result = send(method, path, body, **kwargs)
            if method == 'PUT' and path == azure.scope.admin_path and body['properties']['sid'] == JOB_IDENTITY:
                raise DeploymentError('Synthetic lost response after the administrator changed')
            return result

        with mock.patch.object(azure, 'request', side_effect=response):
            self.assertEqual(self.complete(azure)['phase'], 'complete')
        self.assertEqual(azure.events.count(('admin', JOB_IDENTITY)), 1)
        self.assertEqual(azure.principal, DBA)

    def test_recovery_uses_cloud_receipt_without_local_state(self):
        azure = Azure()
        self.interrupted(azure)
        with self.assertRaisesRegex(ValueError, 'attempt may still be active'):
            sql_bootstrap.recover(CONFIG, azure, self.workspace, self.save)
        self.assertEqual(azure.events, [])
        recovery = sql_bootstrap.recover(CONFIG, azure, self.workspace, self.save, interrupt=True)
        self.assertEqual(azure.events, [('execution', 'stopped'), ('admin', DBA), ('job', 'deleted'),
                                        ('receipt', 'recovered', JOB_IDENTITY)])
        self.assertEqual(recovery['phase'], 'recovered')
        checkpoint, = self.checkpoints
        self.assertTrue(checkpoint.pop('observedAtUtc'))
        self.assertEqual(checkpoint, recovery)

    def test_lost_restore_response_keeps_recovery_pending_even_if_old_dba_is_visible(self):
        azure = Azure()
        self.interrupted(azure, principal=DBA)
        azure.execution_status = None
        send = azure.request

        def response(method, path, body=None, **kwargs):
            if method == 'PUT' and path == azure.scope.admin_path and body['properties']['sid'] == DBA:
                raise DeploymentError('Synthetic lost restore response while the prior grant is pending')
            return send(method, path, body, **kwargs)

        with mock.patch.object(azure, 'request', side_effect=response):
            with self.assertRaisesRegex(ValueError, 'did not acknowledge DBA group restoration'):
                sql_bootstrap.recover(CONFIG, azure, self.workspace, self.save, interrupt=True)
        self.assertEqual(azure.receipt['phase'], 'pending')
        self.assertIsNotNone(azure.job)
        self.assertEqual(self.checkpoints, [])

        azure.principal = JOB_IDENTITY
        result = sql_bootstrap.recover(CONFIG, azure, self.workspace, self.save, interrupt=True)
        self.assertEqual(result['phase'], 'recovered')
        self.assertEqual(azure.principal, DBA)
        self.assertIsNone(azure.job)

    def test_recovery_does_not_replace_a_foreign_administrator(self):
        azure = Azure()
        self.interrupted(azure, principal=FOREIGN_IDENTITY)
        azure.job = None
        with self.assertRaisesRegex(ValueError, 'unexpected SQL Entra administrator'):
            sql_bootstrap.recover(CONFIG, azure, self.workspace, self.save, interrupt=True)
        self.assertEqual(azure.principal, FOREIGN_IDENTITY)
        self.assertEqual(azure.events, [])
        self.assertEqual(azure.receipt['phase'], 'pending')
        self.assertEqual(self.checkpoints, [])

    def test_only_the_ephemeral_system_identity_is_accessible_to_worker(self):
        azure = Azure()
        self.interrupted(azure)
        self.assertEqual(azure.job['identity']['type'], 'SystemAssigned, UserAssigned')
        self.assertEqual(azure.job['identity']['userAssignedIdentities'], {PULL_IDENTITY: {}})
        properties = azure.job['properties']
        self.assertEqual(properties['configuration']['identitySettings'], [
            {'identity': PULL_IDENTITY, 'lifecycle': 'None'}, {'identity': 'system', 'lifecycle': 'Main'},
        ])
        container, = properties['template']['containers']
        self.assertTrue(container['image'].endswith('@' + DIGEST))
        self.assertEqual(container['command'], ['python', '-B', '-m', 'credential_broker.bootstrap_sql'])
        self.assertEqual({item['name']: item['value'] for item in container['env']}, {
            'SQL_BOOTSTRAP_RESOURCE_STEM': CONFIG['resourceStem'],
            'SQL_BOOTSTRAP_SERVER': SQL_HOSTNAME,
            'SQL_BOOTSTRAP_CREDENTIAL_SCHEMA_CLIENT_ID': SCHEMA_IDENTITIES['credentials'],
            'SQL_BOOTSTRAP_PORTAL_SCHEMA_CLIENT_ID': SCHEMA_IDENTITIES['portal'],
        })
