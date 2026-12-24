"""段階配備、通知ジョブの権限境界、独立した死活監視の合成検査。"""

import json
import re
import unittest

from deployment.helpers.paths import ENVIRONMENT_NAME_MAX_LENGTH, PRODUCT_NAME_MAX_LENGTH
from tests.deployment.test_notification_email import EmailExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


class RuntimeExpression(EmailExpression):
    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[:2] == ('call', 'environment'):
            return {'suffixes': {'storage': 'storage.example.com'}}
        if tree[:2] == ('call', 'subscription'):
            return {'subscriptionId': '<AZURE_SUBSCRIPTION_ID>', 'id': parameters.get('subscriptionScope')}
        return super().evaluate(parameters, index, tree, bindings)


class NotificationRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep('infra/modules/monitoring/notification-runtime.bicep')
        cls.resources = list(template_resources(cls.template))
        cls.modules = {r['name'].split('-notification-')[1].split("'")[0]: r
                       for r in cls.resources if r['type'] == 'Microsoft.Resources/deployments'}
        cls.job = cls.modules['job']['properties']['template']
        cls.jobs = cls.job['resources']
        cls.config = cls.jobs['job']['properties']['configuration']

    def phase(self, phase):
        reader = RuntimeExpression('[true()]', self.template['variables'])
        data = {'settings': {'phase': phase}}
        return [r for r in self.resources if reader.resolve(r['condition'], data)]

    def test_each_phase_creates_only_its_own_dependencies(self):
        self.assertFalse(self.template.get('outputs'))
        self.assertEqual(self.template['parameters']['settings']['type'], 'secureObject')
        self.assertEqual(self.template['parameters']['contact']['type'], 'secureObject')
        self.assertEqual(self.phase('prepare'), [self.modules['domain']])
        self.assertEqual(self.phase('link'), [self.modules['link']])
        jobs = [r for r in self.resources if r not in (self.modules['domain'], self.modules['link'])]
        self.assertEqual(self.phase('job'), [r for r in jobs if r != self.modules['sender']])
        self.assertEqual(self.phase('probe'), [self.modules['delivery'], self.modules['sender']])
        self.assertEqual(self.phase('standby'), [self.modules['delivery'], self.modules['sender']])
        self.assertEqual(self.phase('live'), jobs)
        self.assertEqual(self.template['parameters']['senderSubnetId']['defaultValue'], '')
        self.assertEqual(self.modules['sender']['properties']['parameters']['senderSubnetId']['value'],
                         "[parameters('senderSubnetId')]")
        self.assertTrue(any('-notification-sender' in item for item in self.modules['job']['dependsOn']))
        with self.assertRaisesRegex(ValueError, 'notification phase'):
            self.phase('other')

    def test_service_names_are_stable_across_dns_validation_and_scoped_to_subscription(self):
        prepare = self.modules['domain']['properties']['parameters']
        arguments = self.modules['link']['properties']['parameters']
        for key in ('emailServiceName', 'dataLocation', 'domainName', 'tags'):
            self.assertEqual(prepare[key], arguments[key])
        max_stem = 'e' * ENVIRONMENT_NAME_MAX_LENGTH + '-' + 'p' * PRODUCT_NAME_MAX_LENGTH

        def names(stem, phase='prepare', scope='synthetic-subscription'):
            reader = RuntimeExpression('[true()]', self.template['variables'])
            data = {'settings': {'phase': phase}, 'stem': stem, 'subscriptionScope': scope}
            return tuple(reader.resolve(arguments[key]['value'], data)
                         for key in ('emailServiceName', 'communicationServiceName'))

        for stem in ('dev-example', 'stg-example', 'prod-ex-ample', max_stem):
            with self.subTest(stem=stem):
                email, acs = names(stem)
                self.assertEqual((email, acs), names(stem, phase='link'))
                self.assertRegex(email, rf'^email-{stem}-[a-z0-9]{{13}}$')
                self.assertEqual(acs, 'acs-' + email.removeprefix('email-'))
                for name in (email, acs):
                    self.assertLessEqual(len(name), 63)
                    self.assertRegex(name, r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
                if stem == max_stem:
                    self.assertEqual((len(email), len(acs)), (37, 35))
                self.assertNotEqual((email, acs), names(stem, scope='other-subscription'))

    def test_worker_uses_fixed_digest_and_bounded_schedule(self):
        config = self.config
        self.assertEqual((config['triggerType'], config['replicaTimeout'], config['replicaRetryLimit']),
                         ('Schedule', 240, 0))
        self.assertEqual(config['scheduleTriggerConfig'],
                         {'cronExpression': '*/5 * * * *', 'parallelism': 1, 'replicaCompletionCount': 1})
        container, = self.jobs['job']['properties']['template']['containers']
        reader = RuntimeExpression('[true()]', self.job.get('variables', {}))
        targets = {'workspace': 'workspace-example', 'apimPremium': False}
        args = {'stem': 'sample', 'imageDigest': 'sha256:' + '0' * 64, 'registryServer': 'registry.example.com',
                'storageAccountName': 'example', 'identity': {'clientId': '<JOB_CLIENT_ID>'}, 'targets': targets,
                'profile': 'dev', 'monitoringGroupName': 'group-example', 'live': False}
        self.assertEqual(reader.resolve(container['image'], args),
                         'registry.example.com/notification-worker@' + args['imageDigest'])
        env = {v['name']: v for v in reader.resolve(container['env'], args)}
        self.assertEqual(env['NOTIFICATION_STATE_URL']['value'],
                         'https://example.blob.storage.example.com/notifications/state.json')
        self.assertEqual(env['NOTIFICATION_ENABLED']['value'], 'false')
        self.assertEqual(env['NOTIFICATION_MODE']['value'], 'trial')
        self.assertNotIn('NOTIFICATION_OUTBOX_URL', env)
        self.assertEqual(env['AZURE_CLIENT_ID']['value'], '<JOB_CLIENT_ID>')
        self.assertEqual(json.loads(env['NOTIFICATION_TARGETS']['value']), targets)
        live = {v['name']: v for v in reader.resolve(container['env'], {**args, 'live': True})}
        self.assertEqual(live['NOTIFICATION_MODE']['value'], 'monitor')
        self.assertEqual(live['NOTIFICATION_ENABLED']['value'], 'true')
        self.assertEqual(live['NOTIFICATION_OUTBOX_URL']['value'],
                         'https://example.blob.storage.example.com/notification-outbox/queue.json')
        self.assertFalse({'NOTIFICATION_ACS_HOST', 'NOTIFICATION_RECIPIENTS'} & set(live))

    def test_state_identity_and_pull_identity_are_isolated(self):
        self.assertEqual(self.jobs['container']['properties'], {'publicAccess': 'None'})
        grant = self.jobs['stateGrant']
        self.assertIn("'default', 'notifications'", grant['scope'])
        self.assertEqual(grant['properties']['roleDefinitionId'], "[variables('stateRoleId')]")
        self.assertEqual(self.job['variables']['stateRoleId'],
                         "[if(parameters('live'), resourceId('Microsoft.Authorization/roleDefinitions', "
                         "guid(resourceGroup().id, 'notification-outbox')), variables('stateReaderRoleId'))]")
        self.assertEqual(self.job['variables']['stateReaderRoleId'],
                         "[subscriptionResourceId('Microsoft.Authorization/roleDefinitions', "
                         "'2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')]")
        self.assertEqual(grant['properties']['principalId'], "[parameters('identity').principalId]")
        registry, = self.config['registries']
        self.assertEqual(self.config['identitySettings'],
                         [{'identity': registry['identity'], 'lifecycle': 'None'},
                          {'identity': "[parameters('identity').id]", 'lifecycle': 'Main'}])
        authorization = self.jobs['pullGrant']['properties']
        self.assertEqual(authorization['conditionVersion'], '2.0')
        self.assertIn("reference('pull'", authorization['principalId'])
        reader = RuntimeExpression('[true()]', self.job.get('variables', {}), functions=self.job['functions'])
        condition = reader.resolve(authorization['condition'], {})
        self.assertEqual(condition.count('StringEqualsIgnoreCase'), 1)
        self.assertIn("StringEqualsIgnoreCase 'notification-worker'", condition)

    def test_metric_permissions_are_read_only_and_assigned_at_the_target(self):
        roles = [r['properties'] for r in self.resources if r['type'] == 'Microsoft.Authorization/roleDefinitions']
        self.assertEqual(len(roles), 2)
        self.assertEqual({p['actions'][0] for r in roles for p in r['permissions']},
                         {'Microsoft.Insights/Components/CurrentBillingFeatures/Read', 'Microsoft.Insights/Metrics/Read'})
        for role in roles:
            permission, = role['permissions']
            self.assertEqual(list(permission), ['actions'])
            self.assertEqual(len(permission['actions']), 1)
        bindings = list(template_resources(self.modules['network']['properties']['template']))
        self.assertEqual({r['scope'].split("'")[1] for r in bindings if r['type'].endswith('/roleAssignments')},
                         {'Microsoft.Network/applicationGateways', 'Microsoft.Network/azureFirewalls'})
        self.assertIn('Microsoft.ApiManagement/service', self.jobs['apimMetrics']['scope'])
        self.assertEqual(self.jobs['apimMetrics']['condition'], "[parameters('targets').apimPremium]")
        self.assertTrue(all(r.get('scope') for r in self.resources if r['type'].endswith('/roleAssignments')))

    def test_workspace_table_access_follows_the_active_queries(self):
        logs, health = [r['properties'] for r in self.resources if r['type'].endswith('/roleAssignments')
                        and r['properties'].get('conditionVersion') == '2.0']
        self.assertEqual(logs['roleDefinitionId'], health['roleDefinitionId'])
        self.assertEqual(self.modules['sender']['properties']['parameters']['readerRoleId']['value'],
                         health['roleDefinitionId'])
        standard = {
            'AzureActivity', 'AzureMetrics', 'ApiManagementGatewayLogs', 'ContainerAppConsoleLogs', 'StorageBlobLogs',
            'AppRequests', 'AppDependencies', 'AppExceptions', 'AppTraces', 'AppEvents',
            'AppMetrics', 'AppPageViews', 'AppBrowserTimings', 'AppAvailabilityResults',
        }
        for payload in ('', 'namespace-example'):
            reader = RuntimeExpression('[true()]', self.template['variables'])
            condition = reader.resolve(logs['condition'], {'targets': {'payloadEventHub': payload}})
            expected = standard | ({'AGWAccessLogs', 'AZMSArchiveLogs'} if payload else set())
            self.assertCountEqual(re.findall(r"tables:name\] StringEquals '([^']+)'", condition), expected)
        self.assertEqual(health['condition'].count('StringEquals'), 1)
        self.assertIn("StringEquals 'ContainerAppConsoleLogs'", health['condition'])
        self.assertNotEqual(logs['principalId'], health['principalId'])

    def test_emergency_monitor_detects_failures_and_missing_heartbeats(self):
        alert, = [r for r in self.resources if r['type'].endswith('/scheduledQueryRules')]
        self.assertEqual(alert['identity']['type'], 'SystemAssigned')
        props = alert['properties']
        self.assertTrue(props['enabled'] and props['autoMitigate'])
        self.assertEqual((props['evaluationFrequency'], props['windowSize']), ('PT5M', 'PT15M'))
        reader = RuntimeExpression('[true()]', self.template['variables'])
        args = {'stem': 'sample', 'environmentId': 'env-example'}
        condition, = reader.resolve(props['criteria']['allOf'], args)
        self.assertEqual((condition['timeAggregation'], condition['operator'], condition['threshold']),
                         ('Count', 'GreaterThan', 0))
        for clause in ('_ResourceId =~ "env-example"', 'ContainerName =~ "notification-worker"',
                       'JobName =~ "job-sample-notify"', 'JobName startswith "job-sample-notify-"',
                       'notification-worker:healthy', 'notification-worker:failed', 'Failed > 0 or Healthy == 0'):
            self.assertIn(clause, condition['query'])
        self.assertEqual(reader.resolve(props['actions']['actionGroups'], args),
                         [('Microsoft.Insights/actionGroups', 'ag-sample-notification-health')])
