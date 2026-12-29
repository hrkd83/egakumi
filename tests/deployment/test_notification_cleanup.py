"""通知の配備記録、共有先、専用権限を合成ARMで照合する。"""
import copy
import json
import unittest
from uuid import UUID, uuid5

from tests.support.configuration_fixtures import mail_subnet
from tests.support.cleanup_fixtures import CleanupFixture, FakeTransport, InventoryTransport, cleanup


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


class NotificationExecutionPagesTests(unittest.TestCase):
    group = '/subscriptions/<AZURE_SUBSCRIPTION_ID>/resourceGroups/rg-example'
    jobs = group + '/providers/Microsoft.App/jobs'
    history = jobs + '/caj-example-mail/executions'
    first = history + '?api-version=' + cleanup.API['containerApps']
    paging = '&pageSize=1&skipToken=synthetic%2Bpage%2F2%3D'
    next_link = 'https://management.azure.com' + first + paging

    def test_history_follows_same_job_and_preserves_opaque_continuation(self):
        first = NotificationTransport.collection([{'name': 'caj-example-mail-1', 'properties': {'status': 'Succeeded'}}])
        first['body']['nextLink'] = self.next_link
        second = NotificationTransport.collection([{'name': 'caj-example-mail-2', 'properties': {'status': 'Running'}}])
        transport = InventoryTransport(FakeTransport(), self.history, [first, second])
        rows = list(cleanup._notification_collection(transport, self.history, 'containerApps'))
        self.assertEqual([item['properties']['status'] for item in rows], ['Succeeded', 'Running'])
        self.assertEqual([item['id'] for item in rows], [self.history + '/caj-example-mail-' + n for n in ('1', '2')])
        self.assertEqual([call['path'] for call in transport.calls], [self.first, self.first + self.paging])
        self.assertEqual(transport.mutations(), [])

    def assert_rejected(self, collection, api, *links):
        pages = [{'statusCode': 200, 'body': {'value': [], 'nextLink': link}} for link in links]
        transport = InventoryTransport(FakeTransport(), collection, pages)
        with self.assertRaises(cleanup.CleanupError):
            list(cleanup._notification_collection(transport, collection, api))
        # 拒否した URL への要求や、循環による再取得が発生していないことを確認する。
        self.assertEqual(len(transport.calls), len(links))
        self.assertEqual(transport.mutations(), [])

    def test_execution_history_rejects_redirects_duplicate_keys_filters_and_cycles(self):
        for link in (
            self.next_link.replace('management.azure.com', 'other.invalid'),
            self.next_link.replace('caj-example-mail', 'caj-example-watch'),
            self.next_link + '&pageSize=2',
            self.next_link + '&skipToken=other',
            self.next_link + '&$filter=status%20eq%20Succeeded',
            self.next_link.replace('pageSize=1', 'pageSize=0'),
            self.next_link.replace('pageSize=1', 'pageSize=invalid'),
            self.next_link.replace(self.paging, '&pageSize=1&skipToken='),
        ):
            with self.subTest(link=link):
                self.assert_rejected(self.history, 'containerApps', link)
        self.assert_rejected(self.history, 'containerApps', self.next_link, self.next_link)

    def test_job_paging_keys_are_rejected_for_other_collections(self):
        for path, api in ((self.jobs, 'containerApps'),
                          (self.group + '/providers/Microsoft.Authorization/roleAssignments', 'authorization')):
            for option in ('&pageSize=1', '&skipToken=synthetic'):
                with self.subTest(path=path, option=option):
                    self.assert_rejected(path, api, path + '?api-version=' + cleanup.API[api] + option)


class NotificationCleanupTests(CleanupFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.raw['network']['subnetPrefixes']['mail'] = mail_subnet()
        self.raw['monitoring']['notificationSettings'] = {
            'phase': 'prepare', 'dataLocation': 'Japan', 'domainName': 'alerts.example.com',
        }
        self.write_configuration()
        base = self.monitor_rg + '/providers/Microsoft.App/'
        self.identity_rg = cleanup._rg_id(self.configuration, 'id')
        self.shared = self.svc_rg + '/providers/Microsoft.App/managedEnvironments/cae-test-egakumi-certificate'
        self.mail = base + 'managedEnvironments/cae-test-egakumi-mail'
        self.subnet = cleanup.subnet_resource_id(self.configuration, 'mail')
        self.managed = '/subscriptions/' + self.configuration['subscriptionId'] + '/resourceGroups/ME-fixture-mail'
        self.jobs = [base + 'jobs/caj-test-egakumi-' + suffix for suffix in ('notify', 'mail', 'watch')]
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
            }, location='japaneast', module='monitor'),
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
        for job, runtime in zip(self.jobs, ('notify', 'notify-send', 'notify-send')):
            resources[job] = resource(job, 'Microsoft.App/jobs', {
                'environmentId': self.shared if job == self.jobs[0] else self.mail,
                'configuration': {'secrets': [{'name': 'recipients', 'value': 'PRIVATE_SENTINEL'}]},
            }, location='japaneast', module='monitor')
            pull = 'notify-pull' if runtime == 'notify' else 'mail-pull'
            resources[job]['identity'] = {'type': 'UserAssigned', 'userAssignedIdentities': {
                self.identity_rg + base + pull: {}, self.identity_rg + base + runtime: {},
            }}
        for phase, targets in (('domain', [self.email, self.domain]), ('link', [self.acs])):
            identifier = self.deployment + phase
            resources[identifier] = {'id': identifier, 'properties': {
                'outputResources': [{'id': target} for target in targets],
            }}
        return NotificationTransport(resources)

    def test_deploy_checks_current_mail_resources_but_cleanup_still_needs_history(self):
        transport = self.transport()
        for suffix in ('domain', 'link'):
            del transport.resources[self.deployment + suffix]
        self.assertEqual(cleanup._notification_mail(self.configuration, transport, require_history=False),
                         [self.acs, self.domain, self.email])
        with self.assertRaises(cleanup.CleanupError):
            cleanup._notification_mail(self.configuration, transport)
        transport.resources[self.acs]['properties']['disableLocalAuth'] = False
        with self.assertRaises(cleanup.CleanupError):
            cleanup._notification_mail(self.configuration, transport, require_history=False)
        self.assertEqual(transport.mutations(), [])

    def add_iam(self, transport):
        principal = guid('synthetic-monitor')
        identity = self.identity_rg + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-test-egakumi-notify'
        transport.resources[identity] = resource(identity, 'Microsoft.ManagedIdentity/userAssignedIdentities',
                                                 {'principalId': principal}, location='japaneast', module='id')
        definitions, grants = [], []
        outbound = guid('synthetic-notification-delivery')
        transport.resources[identity + '-send'] = resource(identity + '-send',
            'Microsoft.ManagedIdentity/userAssignedIdentities', {'principalId': outbound}, location='japaneast', module='id')
        storage = self.svc_rg + '/providers/Microsoft.Storage/storageAccounts/sttestegakumicert'
        for kind, title, groups, target, permissions in (
            ('outbox', 'outbox', [self.svc_rg], storage + '/blobServices/default/containers/notification-outbox',
             {'actions': ['Microsoft.Storage/storageAccounts/blobServices/containers/read'],
              'dataActions': ['Microsoft.Storage/storageAccounts/blobServices/containers/blobs/' + verb
                              for verb in ('read', 'write')]}),
            ('alert-reader', 'alert reader', [self.monitor_rg], self.workspace_id,
             {'actions': ['Microsoft.AlertsManagement/alerts/read']}),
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
        for case in ('job', 'identity', 'foreign-pull', 'foreign-runtime', 'module', 'subnet', 'retention'):
            with self.subTest(case=case):
                transport = self.transport()
                if case == 'job':
                    transport.resources[self.jobs[1]]['properties']['environmentId'] = self.shared
                elif case == 'identity':
                    transport.resources[self.jobs[0]]['identity']['userAssignedIdentities']['other'] = {}
                elif case in ('foreign-pull', 'foreign-runtime'):
                    assigned = transport.resources[self.jobs[1]]['identity']['userAssignedIdentities']
                    path, = [key for key in assigned if key.endswith('-pull' if case == 'foreign-pull' else '-send')]
                    assigned[path.replace(self.identity_rg, self.svc_rg)] = assigned.pop(path)
                elif case == 'module':
                    transport.resources[self.mail]['tags']['module'] = 'other'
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
