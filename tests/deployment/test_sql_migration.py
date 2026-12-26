"""SQL基盤と、アプリ配備に限る移行権限の開始・回収を合成データで確認する。"""

from contextlib import contextmanager
from pathlib import Path
import unittest
from unittest import mock
from uuid import NAMESPACE_URL, UUID, uuid5

from tests import REPOSITORY
from deployment.helpers import sql_migration as migration


def guid(purpose):
    return str(uuid5(NAMESPACE_URL, 'https://example.invalid/sql-migration/' + purpose))


CONFIG = {'subscriptionId': guid('subscription'), 'tenantId': guid('tenant'), 'resourceStem': 'syn-dev',
          'resourceGroupNames': {'svc': 'rg-syn-dev-svc', 'id': 'rg-syn-dev-id'}}
DIGEST = 'sha256:' + 'a' * 64


def construct(purpose):
    name = f'id-syn-dev-{purpose}'
    identifier = (f"/subscriptions/{CONFIG['subscriptionId']}/resourceGroups/rg-syn-dev-id/providers/"
                  'Microsoft.ManagedIdentity/userAssignedIdentities/' + name)
    return {'id': identifier, 'name': name, 'clientId': guid(purpose + '-client'), 'principalId': guid(purpose + '-object')}


class SqlWindow:
    def __init__(self, selected, events):
        self.selected = selected
        self.events = events
        self.principal = None
        self.sessions = []
        self.rows = []

    @contextmanager
    def open(self, config, selected):
        assert selected == self.selected
        self.events.append('enter-dba-window')
        yield self
        self.events.append('leave-dba-window')

    def execute(self, statement, *parameters):
        if 'FROM sys.database_principals WHERE name=? OR sid=?' in statement:
            self.rows = [self.principal] if self.principal else []
        elif 'CREATE USER' in statement:
            self.events.append('grant')
            self.principal = (self.selected.identity['name'], self.selected.sid, 'E')
        elif statement.startswith('SELECT IS_ROLEMEMBER'):
            self.rows = [(1,)]
        elif 'DENY CONNECT' in statement:
            self.events.append('deny')
        elif 'sp_dropextendedproperty' in statement:
            pass
        elif statement.startswith('SELECT session_id'):
            self.rows = [(value,) for value in self.sessions]
        elif ' KILL ' in statement:
            self.events.append('kill')
            self.sessions.clear()
        elif 'DROP USER' in statement:
            self.events.append('drop')
            self.principal = None
        else:
            raise AssertionError('unexpected SQL')
        return self

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0]


class SqlMigrationTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.transport = mock.Mock()
        self.identity = construct('credential-schema')
        self.runtime_ids = {purpose: construct(purpose) for purpose in ('credential-broker', 'credential-reconcile', 'portal-pull')}
        self.identities = {identity['id']: {**identity, 'tenantId': CONFIG['tenantId']}
                           for identity in self.runtime_ids.values()}
        with mock.patch.object(migration.sql_foundation, 'verify_identity'), \
             mock.patch.object(migration.sql_foundation, 'verify_database'):
            self.gateway = migration.target(CONFIG, 'gateway', self.transport, self.identity)
            self.portal = migration.target(CONFIG, 'portal', self.transport, construct('portal-schema'))
        self.db = SqlWindow(self.gateway, self.events)
        self.job = {'id': self.gateway.job_id,
                    'identity': {'type': 'UserAssigned', 'userAssignedIdentities': {self.identity['id']: {}}},
                    'properties': {'environmentId': self.gateway.environment_id, 'configuration': {'triggerType': 'Manual'},
                        'template': {'containers': [{'name': 'schema', 'image': 'crsyndevapp.azurecr.io/credential-broker@' + DIGEST,
                            'command': ['python', '-m', 'credential_broker.cli'], 'args': ['migrate'],
                            'resources': {'cpu': 0.5, 'memory': '1Gi'}, 'env': [
                                {'name': 'AZURE_SQL_SERVER', 'value': self.gateway.server_host},
                                {'name': 'AZURE_SQL_DATABASE', 'value': self.gateway.database},
                                {'name': 'AZURE_CLIENT_ID', 'value': self.identity['clientId']},
                                {'name': 'SQL_RUNTIME_USER_NAME', 'value': 'id-syn-dev-credential-broker'},
                                {'name': 'SQL_RECONCILE_USER_NAME', 'value': 'id-syn-dev-credential-reconcile'},
                                {'name': 'SQL_RUNTIME_CLIENT_ID', 'value': self.runtime_ids['credential-broker']['clientId']},
                                {'name': 'SQL_RECONCILE_CLIENT_ID', 'value': self.runtime_ids['credential-reconcile']['clientId']},
                                {'name': 'BROKER_PROFILES_JSON', 'value': '{}'},
                            ]}]}}}
        self.active = False
        self.ready = False
        self.start_response = 'immediate'
        self.execution_template = None
        self.transport.request.side_effect = self.arm

    def arm(self, method, uri, body=None):
        path = uri.split('?')[0]
        job_id = self.job['id']
        if method == 'GET' and path in self.identities:
            selected = self.identities[path]
            props = {key: selected[key] for key in ('clientId', 'principalId', 'tenantId')}
            return {'statusCode': 200, 'body': {'id': selected['id'], 'name': selected['name'], 'properties': props}}
        if method == 'GET' and path == job_id:
            return {'statusCode': 200, 'body': self.job} if self.ready else {'statusCode': 404}
        if method == 'GET' and path == job_id + '/executions':
            return {'statusCode': 200,
                    'body': {'value': [{'name': 'run-fixture', 'id': path + '/run-fixture',
                                       'properties': {'status': 'Running' if self.active else 'Stopped',
                                                      'template': self.execution_template}}]}}
        if method == 'POST' and path == job_id + '/start':
            self.events.append('start')
            self.assertIsNotNone(self.db.principal)
            self.active = True
            self.execution_template = body
            execution = job_id + '/executions/run-fixture'
            if self.start_response == 'location':
                return {'statusCode': 202, 'headers': {'Location': 'https://management.azure.com' + execution}}
            if self.start_response == 'opaque':
                return {'statusCode': 202, 'headers': {'Location': 'https://management.azure.com/providers/Microsoft.App/operationResults/fixture'}}
            return {'statusCode': 200, 'body': {'name': 'run-fixture', 'id': execution}}
        if method == 'POST' and path == job_id + '/executions/run-fixture/stop':
            self.events.append('stop')
            self.active = False
            return {'statusCode': 202}
        raise AssertionError('unexpected deployment request')

    def prepare(self):
        self.events.append('prepare-job')
        self.ready = True

    def wait(self, config, name, transport):
        self.assertEqual(name, 'run-fixture')
        self.events.append('wait')
        self.active = False

    def test_first_migration_and_repeat_leave_no_schema_user(self):
        for response in ('immediate', 'location', 'opaque'):
            self.events.clear()
            self.start_response = response
            migration.migrate(CONFIG, self.gateway, self.transport, self.prepare, self.wait,
                              image_digest=DIGEST, open_window=self.db.open)
            self.assertEqual(self.events, ['enter-dba-window', 'prepare-job', 'grant', 'start', 'wait',
                                          'deny', 'drop', 'leave-dba-window'])
            self.assertIsNone(self.db.principal)

    def test_worker_failure_revokes_user_and_terminates_session_and_job(self):
        def fail(*args):
            self.db.sessions.append(51)
            raise ValueError('worker failed')

        with self.assertRaisesRegex(ValueError, 'worker failed'):
            migration.migrate(CONFIG, self.gateway, self.transport, self.prepare, fail,
                              image_digest=DIGEST, open_window=self.db.open)
        self.assertEqual(self.events, ['enter-dba-window', 'prepare-job', 'grant', 'start',
                                      'deny', 'kill', 'drop', 'stop'])
        self.assertIsNone(self.db.principal)
        self.assertFalse(self.active)

    def test_resume_cleans_previous_principal_and_job_before_grant(self):
        self.db.principal = (self.identity['name'], self.gateway.sid, 'E')
        self.active = self.ready = True
        migration.migrate(CONFIG, self.gateway, self.transport, self.prepare, self.wait,
                          image_digest=DIGEST, open_window=self.db.open)
        self.assertEqual(self.events, ['enter-dba-window', 'deny', 'drop', 'stop', 'prepare-job',
                                       'grant', 'start', 'wait', 'deny', 'drop', 'leave-dba-window'])

    def test_recovery_refuses_another_principal_with_the_same_name(self):
        self.db.principal = (self.identity['name'], self.portal.sid, 'E')
        with self.assertRaisesRegex(ValueError, 'different user'):
            migration.recover(CONFIG, self.gateway, self.transport, open_window=self.db.open)
        self.assertEqual(self.events, ['enter-dba-window'])

    def test_recovery_removes_a_remaining_session_without_the_sql_user(self):
        self.db.sessions = [51]
        migration.recover(CONFIG, self.gateway, self.transport, open_window=self.db.open)
        self.assertEqual(self.events, ['enter-dba-window', 'kill', 'leave-dba-window'])

    def test_unexpected_job_configuration_stops_before_sql_grant(self):
        container = self.job['properties']['template']['containers'][0]
        for change in ('command', 'environment'):
            with self.subTest(change=change), mock.patch.dict(container):
                if change == 'command':
                    container['command'] = ['unexpected']
                else:
                    container['env'] = [*container['env'], {'name': 'UNAPPROVED_SETTING', 'value': 'fixture'}]
                with self.assertRaisesRegex(ValueError, 'prepared image, command'):
                    migration.migrate(CONFIG, self.gateway, self.transport, self.prepare, self.wait,
                                      image_digest=DIGEST, open_window=self.db.open)
        self.assertNotIn('grant', self.events)
        self.assertNotIn('start', self.events)

    def test_gateway_rejects_unrelated_and_swapped_client_ids_before_sql_grant(self):
        container = self.job['properties']['template']['containers'][0]
        ids = {row['name']: row for row in container['env']}
        runtime = ids['SQL_RUNTIME_CLIENT_ID']
        reconcile = ids['SQL_RECONCILE_CLIENT_ID']
        for row, unrelated in ((runtime, guid('unrelated-runtime')), (reconcile, guid('unrelated-reconcile'))):
            with self.subTest(variable=row['name']), mock.patch.dict(row, value=unrelated):
                self.assert_gateway_stops_before_grant('prepared image, command')
        runtime_id, reconcile_id = runtime['value'], reconcile['value']
        with mock.patch.dict(runtime, value=reconcile_id), mock.patch.dict(reconcile, value=runtime_id):
            self.assert_gateway_stops_before_grant('prepared image, command')

    def test_gateway_rejects_invalid_or_duplicate_readback_identity_before_sql_grant(self):
        identifier = self.runtime_ids['credential-broker']['id']
        identity = self.identities[identifier]
        cases = (
            ({'id': self.runtime_ids['portal-pull']['id']}, 'selected Core foundation'),
            ({'tenantId': guid('another-tenant')}, 'Core SQL identity has changed'),
            ({'clientId': str(UUID(int=0))}, 'selected Core foundation'),
            ({'clientId': self.identity['clientId']}, 'distinct nonzero client IDs'),
            ({'clientId': self.runtime_ids['credential-reconcile']['clientId']}, 'distinct nonzero client IDs'),
        )
        for changes, message in cases:
            with self.subTest(field=next(iter(changes)), message=message), mock.patch.dict(identity, changes):
                self.assert_gateway_stops_before_grant(message)

    def assert_gateway_stops_before_grant(self, message):
        with self.assertRaisesRegex(ValueError, message):
            migration.migrate(CONFIG, self.gateway, self.transport, self.prepare, self.wait,
                              image_digest=DIGEST, open_window=self.db.open)
        self.assertNotIn('grant', self.events)
        self.assertNotIn('start', self.events)

    def test_portal_checks_fixed_managed_identity_connection_and_only_expected_variables(self):
        portal = self.portal
        values = {
            'NODE_ENV': 'production', 'AZURE_TENANT_ID': CONFIG['tenantId'],
            'PORTAL_SQL_AUTH': 'managed-identity',
            'PORTAL_SQL_SERVER': portal.server_host, 'PORTAL_SQL_DATABASE': portal.database,
            'PORTAL_CANONICAL_SQL_SERVER': portal.server_host, 'PORTAL_CANONICAL_SQL_DATABASE': portal.database,
            'AZURE_CLIENT_ID': portal.identity['clientId'],
            'PORTAL_SQL_RUNTIME_USER_NAME': 'id-syn-dev-portal-pull',
            'PORTAL_SQL_RUNTIME_CLIENT_ID': self.runtime_ids['portal-pull']['clientId'],
        }
        container = {'name': 'schema', 'image': 'crsyndevapp.azurecr.io/portal@' + DIGEST,
                     'command': ['node', '--conditions=react-server', '--experimental-strip-types', 'scripts/migrate-auth.ts'],
                     'env': [{'name': key, 'value': value} for key, value in values.items()]}
        self.job = {'id': portal.job_id, 'identity': {'type': 'UserAssigned', 'userAssignedIdentities': {portal.identity['id']: {}}},
                    'properties': {'environmentId': portal.environment_id, 'configuration': {'triggerType': 'Manual'},
                                   'template': {'containers': [container]}}}
        self.db = SqlWindow(portal, self.events)
        migration.migrate(CONFIG, portal, self.transport, self.prepare, self.wait,
                          image_digest=DIGEST, open_window=self.db.open)
        execution_env = {row['name']: row['value'] for row in self.execution_template['containers'][0]['env']}
        self.assertIn(migration.ATTEMPT_VARIABLE, execution_env)
        self.assertEqual(execution_env['PORTAL_SQL_RUNTIME_CLIENT_ID'], self.runtime_ids['portal-pull']['clientId'])
        for name, drift in (('PORTAL_SQL_AUTH', 'local-sql'), ('PORTAL_SQL_RUNTIME_CLIENT_ID', guid('unrelated-portal-id'))):
            entry = next(row for row in container['env'] if row['name'] == name)
            self.events.clear()
            with self.subTest(variable=name), mock.patch.dict(entry, value=drift):
                with self.assertRaisesRegex(ValueError, 'prepared image, command'):
                    migration.migrate(CONFIG, portal, self.transport, self.prepare, self.wait,
                                      image_digest=DIGEST, open_window=self.db.open)
                self.assertNotIn('grant', self.events)
                self.assertNotIn('start', self.events)

    def test_lost_dba_session_reopens_and_removes_access_without_publishing(self):
        cleanup = migration._cleanup
        outcomes = iter((False, True, False))

        def drop_connection_once(*args):
            if next(outcomes):
                raise OSError('synthetic lost DBA connection')
            cleanup(*args)

        with mock.patch.object(migration, '_cleanup', side_effect=drop_connection_once), \
             self.assertRaisesRegex(ValueError, 'access was recovered'):
            migration.migrate(CONFIG, self.gateway, self.transport, self.prepare, self.wait,
                              image_digest=DIGEST, open_window=self.db.open)
        self.assertEqual(self.events.count('enter-dba-window'), 2)
        self.assertEqual(self.events.count('start'), 1)
        self.assertIsNone(self.db.principal)

    def test_portal_and_gateway_bind_different_databases_jobs_and_users(self):
        self.assertEqual(self.gateway.server_id, self.portal.server_id)
        self.assertNotEqual(self.gateway.database_id, self.portal.database_id)
        self.assertNotEqual(self.gateway.job_id, self.portal.job_id)
        self.assertNotEqual(self.gateway.sid, self.portal.sid)
        roles = Path(REPOSITORY, 'infra/modules/management/management-maintenance-roles.bicep').read_text(encoding='utf-8')
        job_diagnostics = roles.split("key: 'jobLiveLogs'", 1)[1].split('resource roles', 1)[0]
        self.assertIn("'Microsoft.App/jobs/logstream/action'", job_diagnostics)
        for operation in ('jobs/start/action', 'jobs/write', 'userAssignedIdentities/assign/action'):
            self.assertNotIn(operation, job_diagnostics)
