"""通知の配備記録、共有先、専用権限を合成ARMで照合する。"""
import copy
import io
import json
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid5

from tests.support.configuration_fixtures import mail_subnet
from tests.support.cleanup_fixtures import CleanupFixture, FakeTransport, cleanup
from operations import cleanup_notification_probe as probe_cli


class NotificationTransport(FakeTransport):
    def request(self, method, path, *, body=None, headers=None):
        identifier = path.split('?', 1)[0]
        if method == 'GET' and (method, identifier) not in self.forced:
            if identifier.endswith(('/domains', '/senderUsernames')):
                return self.collection([item for key, item in self.resources.items()
                                        if key.rsplit('/', 1)[0] == identifier])
            if identifier.endswith('/providers/Microsoft.Authorization/roleAssignments'):
                group = identifier.split('/providers/')[0]
                return self.collection([item for key, item in self.resources.items()
                                        if key.startswith(group + '/') and '/roleAssignments/' in key])
        return super().request(method, path, body=body, headers=headers)

    @staticmethod
    def collection(items):
        return {'statusCode': 200, 'body': {'value': copy.deepcopy(items)}}


def resource(identifier, kind, properties, *, location='global', module='monitor'):
    return {'id': identifier, 'name': identifier.rsplit('/', 1)[-1], 'type': kind, 'location': location,
            'tags': {'azd-product': 'egakumi', 'azd-env-name': 'test', 'module': module},
            'properties': properties}


def guid(*parts):
    return str(uuid5(UUID('11fb06fb-712d-4ddd-98c7-e71bbd588830'), '-'.join(parts)))


class NotificationCleanupTests(CleanupFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.raw['network']['subnetPrefixes']['mail'] = mail_subnet()
        self.raw['monitoring']['notificationSettings'] = {
            'phase': 'prepare', 'dataLocation': 'Japan', 'domainName': 'alerts.example.com',
        }
        self.write_configuration()
        base = self.svc_rg + '/providers/Microsoft.App/'
        self.shared = base + 'managedEnvironments/cae-test-egakumi-certificate'
        self.mail = base + 'managedEnvironments/cae-test-egakumi-mail'
        self.subnet = cleanup.subnet_resource_id(self.configuration, 'mail')
        self.managed = '/subscriptions/' + self.configuration['subscriptionId'] + '/resourceGroups/ME-fixture-mail'
        self.jobs = [base + 'jobs/job-test-egakumi-' + suffix for suffix in ('notify', 'probe', 'mail')]
        prefix = self.monitor_rg + '/providers/Microsoft.Communication/'
        self.email = prefix + 'emailServices/email-test-egakumi-abcdefghijklm'
        self.domain = self.email + '/domains/alerts.example.com'
        self.acs = prefix + 'communicationServices/acs-test-egakumi-abcdefghijklm'
        self.deployment = self.monitor_rg + '/providers/Microsoft.Resources/deployments/test-egakumi-notification-'

    def transport(self):
        resources = {
            self.mail: resource(self.mail, 'Microsoft.App/managedEnvironments', {
                'provisioningState': 'Succeeded', 'infrastructureResourceGroup': 'ME-fixture-mail',
                'vnetConfiguration': {'infrastructureSubnetId': self.subnet},
            }, location='japaneast', module='svc'),
            self.subnet: {'id': self.subnet, 'properties': {'ipConfigurations': [], 'serviceAssociationLinks': []}},
            self.managed: {'id': self.managed},
            self.email: resource(self.email, 'Microsoft.Communication/emailServices', {'dataLocation': 'Japan'}),
            self.domain: resource(self.domain, 'Microsoft.Communication/emailServices/domains',
                                  {'domainManagement': 'CustomerManaged'}),
            self.acs: resource(self.acs, 'Microsoft.Communication/communicationServices', {
                'dataLocation': 'Japan', 'linkedDomains': [self.domain], 'disableLocalAuth': True,
            }),
        }
        base = '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-test-egakumi-'
        for job, runtime in zip(self.jobs, ('notify', 'notify-probe', 'notify-send')):
            resources[job] = resource(job, 'Microsoft.App/jobs', {
                'environmentId': self.mail if job == self.jobs[2] else self.shared,
                'configuration': {'secrets': [{'name': 'recipients', 'value': 'PRIVATE_SENTINEL'}]},
            }, location='japaneast', module='monitor' if job == self.jobs[0] else 'svc')
            pull = 'notify-pull' if runtime == 'notify' else 'mail-pull'
            resources[job]['identity'] = {'type': 'UserAssigned', 'userAssignedIdentities': {
                self.svc_rg + base + pull: {}, self.monitor_rg + base + runtime: {},
            }}
        for phase, targets in (('domain', [self.email, self.domain]), ('link', [self.acs])):
            identifier = self.deployment + phase
            resources[identifier] = {'id': identifier, 'properties': {
                'outputResources': [{'id': target} for target in targets],
            }}
        return NotificationTransport(resources)

    def add_iam(self, transport):
        principal = guid('synthetic-monitor')
        identity = self.monitor_rg + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-test-egakumi-notify'
        transport.resources[identity] = resource(identity, 'Microsoft.ManagedIdentity/userAssignedIdentities',
                                                 {'principalId': principal}, location='japaneast')
        definitions, grants = [], []
        outbound = guid('synthetic-notification-delivery')
        transport.resources[identity + '-send'] = resource(identity + '-send',
            'Microsoft.ManagedIdentity/userAssignedIdentities', {'principalId': outbound}, location='japaneast')
        storage = self.svc_rg + '/providers/Microsoft.Storage/storageAccounts/sttestegakumicert'
        for kind, title, groups, target, permissions in (
            ('outbox', 'outbox', [self.svc_rg], storage + '/blobServices/default/containers/notification-outbox',
             {'dataActions': ['Microsoft.Storage/storageAccounts/blobServices/containers/blobs/' + verb
                              for verb in ('read', 'write')]}),
            ('billing-reader', 'daily cap reader', [self.monitor_rg],
             self.monitor_rg + '/providers/Microsoft.Insights/components/appi-test-egakumi',
             {'actions': ['Microsoft.Insights/Components/CurrentBillingFeatures/Read']}),
            ('metric-reader', 'metric reader', [self.monitor_rg, self.svc_rg, cleanup._rg_id(self.configuration, 'nw')],
             self.workspace_id, {'actions': ['Microsoft.Insights/Metrics/Read']}),
            ('email-delivery', 'email delivery', [self.monitor_rg], self.acs,
             {'actions': ['Microsoft.Communication/CommunicationServices/read',
                          'Microsoft.Communication/CommunicationServices/write']}),
        ):
            role_name = guid(self.acs if kind == 'email-delivery' else groups[0], 'notification-' + kind)
            suffix = '/providers/Microsoft.Authorization/roleDefinitions/' + role_name
            role = groups[0] + suffix
            canonical = '/subscriptions/' + self.configuration['subscriptionId'] + suffix
            transport.resources[role] = {'id': canonical, 'properties': {
                'type': 'CustomRole', 'roleName': 'Notification ' + title + ' ' + groups[0].rsplit('/', 1)[-1],
                'assignableScopes': groups, 'permissions': [permissions],
            }}
            subject = outbound if kind in ('outbox', 'email-delivery') else principal
            grant_key = {'outbox': outbound, 'email-delivery': identity + '-send'}.get(kind, identity)
            grant = target + '/providers/Microsoft.Authorization/roleAssignments/' + guid(target, grant_key, role)
            transport.resources[grant] = {'id': grant, 'properties': {
                'roleDefinitionId': canonical, 'scope': target, 'principalId': subject, 'principalType': 'ServicePrincipal',
            }}
            grants.append(grant)
            definitions.append(role)
        return identity, grants, definitions

    def test_pre_down_removes_only_owned_resources_in_dependency_order_and_checkpoints_mail(self):
        transport = self.transport()
        identity, grants, definitions = self.add_iam(transport)
        unrelated = self.workspace_id + '/providers/Microsoft.Authorization/roleAssignments/' + guid('unrelated')
        transport.resources[unrelated] = {'id': unrelated, 'properties': {'roleDefinitionId': 'unrelated'}}
        snapshots = []
        result = self.pre(transport, checkpoint=snapshots.append)
        self.assertNotIn('PRIVATE_SENTINEL', str(result))
        self.assertEqual(snapshots, [[{'environmentId': self.mail, 'resourceGroupId': self.managed}]])
        self.assertEqual(result['notifications']['status'], 'absent')
        deleted = [call['id'] for call in transport.mutations()]
        self.assertEqual(deleted[:4], [*self.jobs, self.mail])
        self.assertLess(max(map(deleted.index, grants)), min(map(deleted.index, definitions)))
        self.assertEqual(deleted[-3:], [self.acs, self.domain, self.email])
        for identifier in (unrelated, identity, self.managed, self.subnet):
            self.assertIn(identifier, transport.resources)
        self.state['applicationInfrastructure'] = snapshots[0]
        transport.calls.clear()
        self.pre(transport)
        self.assertEqual(transport.mutations(), [])

    def test_foreign_domain_link_deployment_identity_and_manual_grants_stop_before_any_delete(self):
        for case in ('link', 'deployment', 'domain', 'sender', 'tags', 'iam', 'role', 'manual', 'managed', 'location'):
            with self.subTest(case=case):
                transport = self.transport()
                identity, grants, definitions = self.add_iam(transport)
                resources = transport.resources
                if case == 'link':
                    resources[self.acs]['properties']['linkedDomains'].append(self.domain + '.invalid')
                elif case == 'deployment':
                    resources[self.deployment + 'domain']['properties']['outputResources'].pop()
                elif case == 'domain':
                    resources[self.email + '/domains/other.example.com'] = {}
                elif case == 'sender':
                    resources[self.domain + '/senderUsernames/other'] = {}
                elif case == 'tags':
                    resources[identity]['tags']['azd-env-name'] = 'other'
                elif case == 'iam':
                    resources[grants[0]]['properties']['principalId'] = 'other'
                elif case == 'role':
                    resources[definitions[0]]['properties']['permissions'][0]['dataActions'].append('*')
                elif case == 'manual':
                    extra = grants[1].rsplit('/', 1)[0] + '/' + guid('manual')
                    resources[extra] = dict(resources[grants[1]], id=extra)
                elif case == 'managed':
                    resources[self.domain]['properties']['domainManagement'] = 'AzureManaged'
                else:
                    resources[self.email]['properties']['dataLocation'] = 'other'
                self.assert_code('notification-resource-mismatch', lambda: self.pre(transport))
                self.assertEqual(transport.mutations(), [])

    def test_wrong_environment_subnet_or_locked_retention_blocks_all_changes(self):
        for case in ('job', 'identity', 'subnet', 'retention'):
            with self.subTest(case=case):
                transport = self.transport()
                if case == 'job':
                    transport.resources[self.jobs[1]]['properties']['environmentId'] = self.mail
                elif case == 'identity':
                    transport.resources[self.jobs[0]]['identity']['userAssignedIdentities']['other'] = {}
                elif case == 'subnet':
                    transport.resources[self.mail]['properties']['vnetConfiguration']['infrastructureSubnetId'] = 'other'
                else:
                    transport.resources[self.policy_ids[0]] = self.policy(self.policy_ids[0], mode='Locked')
                with self.assertRaises(cleanup.CleanupError):
                    self.pre(transport)
                self.assertEqual(transport.mutations(), [])

    def test_pending_acs_does_not_delete_its_domain_and_retry_finishes(self):
        transport = self.transport()
        transport.keep_after_delete.add(self.acs)
        self.assert_code('cleanup-pending', lambda: self.pre(transport))
        self.assertIn(self.domain, transport.resources)
        self.assertIn(self.email, transport.resources)
        transport.keep_after_delete.clear()
        transport.calls.clear()
        self.pre(transport)
        self.assertEqual([call['id'] for call in transport.mutations()], [self.acs, self.domain, self.email])

    def test_old_params_without_a_mail_subnet_still_allow_owned_teardown(self):
        del self.raw['network']['subnetPrefixes']['mail']
        self.config_path.write_text(json.dumps(self.raw), encoding='utf-8')
        transport = self.transport()
        result = self.pre(transport)
        self.assertEqual(result['notifications']['communication'], [self.acs, self.domain, self.email])
        self.assertIn(self.subnet, transport.resources)

    def test_prepare_only_is_supported_without_link_or_iam(self):
        transport = self.transport()
        del transport.resources[self.acs], transport.resources[self.deployment + 'link']
        result = self.pre(transport)
        self.assertEqual(result['notifications']['communication'], [self.domain, self.email])

    def test_only_the_custom_address_recorded_in_the_link_deployment_can_be_removed(self):
        self.raw['monitoring']['notificationSettings']['senderUsername'] = 'alerts'
        self.write_configuration()
        transport = self.transport()
        custom = self.domain + '/senderUsernames/alerts'
        transport.resources[custom] = {'id': custom, 'properties': {'username': 'alerts'}}
        self.assert_code('notification-resource-mismatch', lambda: self.pre(transport))
        self.assertEqual(transport.mutations(), [])
        transport.resources[self.deployment + 'link']['properties']['outputResources'].append({'id': custom})
        result = self.pre(transport)
        self.assertEqual(result['notifications']['communication'], [self.acs, custom, self.domain, self.email])

    def test_changed_permissions_during_grant_removal_keep_role_and_mail_service(self):
        transport = self.transport()
        _, grants, definitions = self.add_iam(transport)
        original = transport.request

        def change(method, path, **kwargs):
            if method == 'DELETE' and path.split('?', 1)[0] == grants[0]:
                transport.resources[definitions[0]]['properties']['assignableScopes'].append(self.monitor_rg)
            return original(method, path, **kwargs)

        transport.request = change
        self.assert_code('notification-resource-mismatch', lambda: self.pre(transport))
        for identifier in [*definitions, self.acs, self.domain, self.email]:
            self.assertIn(identifier, transport.resources)

    def standby(self):
        self.configuration['monitoring']['notificationSettings']['phase'] = 'standby'
        transport = self.transport()
        resources = transport.resources
        identity, grants, definitions = self.add_iam(transport)
        for identifier in [identity, self.jobs[0], *grants[1:3], *definitions[1:3]]:
            del resources[identifier]
        self.regular = resources[grants[0]]['properties']['scope']
        self.probe = self.regular.rsplit('/', 1)[0] + '/notification-probe'
        self.probe_id = identity + '-probe'
        self.acs_grant = grants[-1]
        self.acs_definition = definitions[-1]
        self.account = self.regular.split('/blobServices/')[0]
        resources[self.account] = resource(self.account, 'Microsoft.Storage/storageAccounts', {},
                                           location='japaneast', module='svc')
        resources[self.regular] = {'id': self.regular}
        resources[self.probe] = {
            'id': self.probe, 'type': 'Microsoft.Storage/storageAccounts/blobServices/containers',
            'etag': '"v1"', 'properties': {'publicAccess': 'None', 'metadata': {'purpose': 'notification-probe'}},
        }
        assigned = guid('synthetic-probe')
        resources[self.probe_id] = resource(self.probe_id, 'Microsoft.ManagedIdentity/userAssignedIdentities',
                                             {'principalId': assigned}, location='japaneast')
        self.probe_grants = []
        for subject in [assigned, resources[grants[0]]['properties']['principalId']]:
            name = guid(self.probe, subject, definitions[0])
            grant = self.probe + '/providers/Microsoft.Authorization/roleAssignments/' + name
            resources[grant] = {'id': grant, 'properties': {
                **resources[grants[0]]['properties'], 'scope': self.probe, 'principalId': subject,
            }}
            self.probe_grants.append(grant)
        for job, mode, offset in [(self.jobs[1], 'probe', 1), (self.jobs[2], 'send', 3)]:
            props = resources[job]['properties']
            props.update(provisioningState='Succeeded', configuration={'triggerType': 'Manual'})
            container = 'notification-probe' if mode == 'probe' else 'notification-outbox'
            storage = self.account.rsplit('/', 1)[1]
            values = {
                'NOTIFICATION_MODE': mode, 'NOTIFICATION_ENABLED': 'true',
                'NOTIFICATION_OUTBOX_URL': f'https://{storage}.blob.core.windows.net/{container}/queue.json',
            }
            if mode == 'send':
                values['NOTIFICATION_PROBE_ONLY'] = 'false'
            props['template'] = {'containers': [{
                'name': 'notification-probe' if mode == 'probe' else 'notification-sender',
                'env': [{'name': key, 'value': value} for key, value in values.items()],
            }]}
            trial = copy.deepcopy(props['template'])
            for item in trial['containers'][0]['env']:
                if item['name'] == 'NOTIFICATION_OUTBOX_URL':
                    item['value'] = f'https://{storage}.blob.core.windows.net/notification-probe/queue.json'
                if item['name'] == 'NOTIFICATION_PROBE_ONLY':
                    item['value'] = 'true'
            resources[job + '/executions'] = {'value': [{'name': 'sample-execution', 'properties': {
                'template': trial,
                'status': 'Succeeded', 'startTime': f'2030-01-01T00:00:0{offset}Z',
                'endTime': f'2030-01-01T00:00:0{offset + 1}Z',
            }}]}
        return transport

    def cleanup_probe(self, transport, **kwargs):
        options = {'queue_empty': True, 'delivery_confirmed': True, 'max_checks': 2, 'wait_seconds': 0}
        return cleanup.cleanup_notification_probe(self.configuration, transport, **{**options, **kwargs})

    def test_probe_access_requires_both_assignments_before_reporting_success(self):
        from deployment.helpers.notification_preflight import NotificationConflict, verify_probe_access
        transport = self.standby()
        self.configuration['monitoring']['notificationSettings']['phase'] = 'probe'
        assets = [self.acs, self.domain, self.email]
        verify_probe_access(self.configuration, transport, assets)
        for path in [self.probe, *self.probe_grants, self.acs_grant]:
            resource = transport.resources.pop(path)
            with self.subTest(path=path), self.assertRaises(NotificationConflict):
                verify_probe_access(self.configuration, transport, assets)
            transport.resources[path] = resource
        self.assertFalse(transport.mutations())

    def test_standby_removes_only_probe_resources_and_can_resume(self):
        transport = self.standby()
        before = copy.deepcopy(transport.resources)
        result = self.cleanup_probe(transport)
        self.assertEqual(result, {'status': 'absent', 'phase': 'standby', 'jobsRemoved': 1, 'assignmentsRemoved': 2,
                                  'containersRemoved': 1, 'identitiesRemoved': 1})
        expected = [self.jobs[1], *self.probe_grants, self.probe, self.probe_id]
        self.assertEqual([item['id'] for item in transport.mutations()], expected)
        self.assertEqual(transport.mutations()[-2]['headers'], {'If-Match': '"v1"'})
        self.assertEqual(transport.resources, {key: value for key, value in before.items() if key not in expected})
        transport.calls.clear()
        self.assertEqual(self.cleanup_probe(transport)['status'], 'absent')
        self.assertFalse(transport.mutations())

    def test_standby_waits_for_both_external_confirmations_and_known_successful_delivery(self):
        for options in ({'queue_empty': False}, {'delivery_confirmed': False}, {'delivery_confirmed': 1}):
            with self.subTest(options=options):
                transport = self.standby()
                self.assert_code('notification-probe-unconfirmed', lambda: self.cleanup_probe(transport, **options))
                self.assertFalse(transport.calls)
        for case in ('phase', 'active', 'uncertain', 'failed', 'later', 'missing', 'schedule', 'old_queue'):
            with self.subTest(case=case):
                transport = self.standby()
                history = transport.resources[self.jobs[2] + '/executions']['value']
                job = transport.resources[self.jobs[2]]['properties']
                if case == 'phase':
                    self.configuration['monitoring']['notificationSettings']['phase'] = 'probe'
                elif case == 'missing':
                    history.clear()
                elif case == 'later':
                    history[0]['properties']['startTime'] = '2030-01-01T00:00:01Z'
                elif case == 'schedule':
                    job['configuration']['triggerType'] = 'Schedule'
                elif case == 'old_queue':
                    job['template']['containers'][0]['env'][2]['value'] = 'https://example.invalid/queue.json'
                else:
                    history[0]['properties']['status'] = {'active': 'Running', 'uncertain': 'Unknown', 'failed': 'Failed'}[case]
                with self.assertRaises(cleanup.CleanupError):
                    self.cleanup_probe(transport)
                self.assertFalse(transport.mutations())

    def test_latest_execution_must_confirm_the_trial_queue_before_cleanup(self):
        for case in ('standby', 'missing', 'unknown-registration', 'mode', 'queue', 'flag', 'duplicate'):
            with self.subTest(case=case):
                transport = self.standby()
                resources = transport.resources
                job = self.jobs[1 if case == 'unknown-registration' else 2]
                history = resources[job + '/executions']['value']
                props = history[0]['properties']
                env = props['template']['containers'][0]['env']
                if case == 'standby':
                    # 正常な試験の後に、通常キューで手動起動し正常終了した場合。
                    history.append({'name': 'later-run', 'properties': {
                        'status': 'Succeeded', 'startTime': '2031-01-01T00:00:01Z',
                        'endTime': '2031-01-01T00:00:02Z', 'template': resources[job]['properties']['template'],
                    }})
                elif case in ('missing', 'unknown-registration'):
                    del props['template']
                elif case == 'duplicate':
                    env.append(copy.deepcopy(env[0]))
                else:
                    key, value = {
                        'mode': ('NOTIFICATION_MODE', 'probe'),
                        'queue': ('NOTIFICATION_OUTBOX_URL', 'https://example.invalid/queue.json'),
                        'flag': ('NOTIFICATION_PROBE_ONLY', 'false'),
                    }[case]
                    next(item for item in env if item['name'] == key)['value'] = value
                self.assert_code('notification-resource-mismatch', lambda: self.cleanup_probe(transport))
                self.assertFalse(transport.mutations())

    def test_foreign_acs_role_and_unowned_probe_resources_are_protected(self):
        for case in ('acs_role', 'acs_scope', 'acs_permission', 'manual', 'owner', 'locked', 'hold', 'etag', 'account'):
            with self.subTest(case=case):
                transport = self.standby()
                resources = transport.resources
                if case == 'acs_role':
                    resources[self.acs_definition]['properties']['assignableScopes'].append(self.svc_rg)
                elif case == 'acs_scope':
                    resources[self.acs_grant]['properties']['scope'] = self.monitor_rg
                elif case == 'acs_permission':
                    resources[self.acs_definition]['properties']['permissions'][0]['actions'].append('*')
                elif case == 'manual':
                    resources[self.probe_grants[0]]['properties']['roleDefinitionId'] = 'other'
                elif case == 'owner':
                    resources[self.probe]['properties']['metadata'].clear()
                elif case == 'locked':
                    resources[self.probe]['properties']['leaseStatus'] = 'Locked'
                elif case == 'hold':
                    resources[self.probe]['properties']['hasLegalHold'] = True
                elif case == 'etag':
                    resources[self.probe]['etag'] = '*'
                else:
                    resources[self.account]['tags']['module'] = 'other'
                self.assert_code('notification-resource-mismatch', lambda: self.cleanup_probe(transport))
                self.assertFalse(transport.mutations())

    def test_any_extra_probe_identity_grant_in_the_five_managed_groups_stops_cleanup(self):
        for role in ('id', 'nw', 'monitor', 'svc', 'maint'):
            with self.subTest(role=role):
                transport = self.standby()
                group = cleanup._rg_id(self.configuration, role)
                grant = group + '/providers/Microsoft.Authorization/roleAssignments/' + guid('additional', role)
                subject = transport.resources[self.probe_id]['properties']['principalId']
                transport.resources[grant] = {'id': grant, 'properties': {
                    'roleDefinitionId': 'unrelated', 'principalId': subject.upper(), 'scope': group,
                }}
                self.assert_code('notification-resource-mismatch', lambda: self.cleanup_probe(transport))
                self.assertFalse(transport.mutations())

    def test_probe_identity_check_needs_complete_lists_and_preserves_other_identities(self):
        transport = self.standby()
        group = cleanup._rg_id(self.configuration, 'nw')
        collection = group + '/providers/Microsoft.Authorization/roleAssignments'
        transport.forced['GET', collection] = 403
        self.assert_code('azure-request-failed', lambda: self.cleanup_probe(transport))
        self.assertFalse(transport.mutations())
        transport.forced.clear()
        grant = collection + '/' + guid('unrelated')
        other = {'id': grant, 'properties': {
            'roleDefinitionId': 'unrelated', 'principalId': guid('other-identity'), 'scope': group,
        }}
        transport.resources[grant] = {'id': grant, 'properties': {'roleDefinitionId': 'unrelated', 'scope': group}}
        self.assert_code('notification-resource-mismatch', lambda: self.cleanup_probe(transport))
        self.assertFalse(transport.mutations())
        transport.resources[grant] = copy.deepcopy(other)
        self.assertEqual(self.cleanup_probe(transport)['status'], 'absent')
        self.assertEqual(transport.resources[grant], other)

    def test_interrupted_probe_cleanup_resumes_after_grants_and_preserves_sender(self):
        transport = self.standby()
        transport.keep_after_delete.add(self.probe)
        self.assert_code('cleanup-pending', lambda: self.cleanup_probe(transport))
        self.assertIn(self.probe_id, transport.resources)
        self.assertIn(self.jobs[2], transport.resources)
        transport.keep_after_delete.clear()
        transport.calls.clear()
        self.cleanup_probe(transport)
        self.assertEqual([call['id'] for call in transport.mutations()], [self.probe, self.probe_id])

    cli_args = ['--config', 'params.example.json', '--runtime-root', 'synthetic-root',
                '--execute', '--confirm-delivery', '--confirm-empty-queue']

    def invoke_cli(self, arguments, *, success=False):
        captured, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(captured), redirect_stderr(errors):
            result = probe_cli.main(arguments)
        self.assertEqual(errors.getvalue(), '')
        self.assertNotIn('PRIVATE_SENTINEL', captured.getvalue())
        self.assertEqual(result, 0 if success else 1)
        message = json.loads(captured.getvalue())
        if not success:
            self.assertEqual(message, {'status': 'failed'})
        return message

    def test_cli_requires_three_explicit_flags_without_abbreviation_or_input_disclosure(self):
        with patch.object(probe_cli.OperationContext, 'load') as load:
            for switch in self.cli_args[-3:]:
                self.invoke_cli([item for item in self.cli_args if item != switch])
            self.invoke_cli(self.cli_args[:-1] + ['--confirm-empty'])
            self.invoke_cli(self.cli_args + ['--PRIVATE_SENTINEL'])
            load.assert_not_called()

    def test_cli_reads_again_under_lock_and_runs_all_requests_and_receipt_inside_the_lock(self):
        transport = self.standby()
        for module, group in [('svc', self.svc_rg), ('monitor', self.monitor_rg)]:
            transport.resources[group] = resource(group, 'Microsoft.Resources/resourceGroups', {}, module=module)
        context = probe_cli.OperationContext(Path('params.example.json'), self.configuration, self.state,
                                              object(), transport)
        events, receipts = [], []
        original = transport.request

        def request(*args, **kwargs):
            self.assertEqual(events[-1], 'load-locked')
            return original(*args, **kwargs)

        @contextmanager
        def lock():
            events.append('lock')
            yield
            events.append('unlock')

        def read(path, *, runtime_root):
            self.assertEqual(path, context.config_path)
            self.assertEqual(runtime_root, Path('synthetic-root'))
            events.append('load-locked' if events else 'load')
            return context

        def record(kind, result):
            events.append('record')
            receipts.append((kind, result))

        transport.request = request
        with patch.object(probe_cli.OperationContext, 'load', side_effect=read), \
                patch.object(context, 'locked', side_effect=lock), patch.object(context, 'record', side_effect=record):
            message = self.invoke_cli(self.cli_args, success=True)
        self.assertEqual(events, ['load', 'lock', 'load-locked', 'record', 'unlock'])
        self.assertEqual(message['assignmentsRemoved'], 2)
        self.assertEqual(receipts, [('notification-probe-cleanup', message)])

    def test_cli_rejects_a_changed_selection_and_hides_unexpected_error_details(self):
        transport = self.standby()
        initial = probe_cli.OperationContext(Path('params.example.json'), self.configuration, self.state,
                                              object(), transport)
        changed = copy.copy(initial)
        changed.workspace = object()
        for next_load in (changed, RuntimeError('PRIVATE_SENTINEL')):
            with patch.object(probe_cli.OperationContext, 'load', side_effect=[initial, next_load]), \
                    patch.object(initial, 'locked') as locked:
                self.invoke_cli(self.cli_args)
                locked.assert_called_once_with()
                self.assertFalse(transport.calls)
