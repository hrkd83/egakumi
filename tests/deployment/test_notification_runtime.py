"""一括配備、通知ジョブの権限境界、独立した死活監視の合成検査。"""

import json
import re
import unittest
from unittest.mock import Mock, patch

from deployment.helpers.paths import ENVIRONMENT_NAME_MAX_LENGTH, PRODUCT_NAME_MAX_LENGTH
from operations import link_notification_domain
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
        cls.state = cls.modules['state']['properties']['template']
        cls.grants = list(template_resources(cls.state))
        cls.jobs = list(template_resources(cls.job))
        cls.worker, = [r for r in cls.jobs if r['type'] == 'Microsoft.App/jobs']
        cls.config = cls.worker['properties']['configuration']

    def phase(self, phase):
        reader = RuntimeExpression('[true()]', self.template['variables'])
        data = {'settings': {'phase': phase}}
        return [r for r in self.resources if reader.resolve(r['condition'], data)]

    def test_runtime_accepts_only_operational_delivery_and_deploys_all_dependencies(self):
        self.assertFalse(self.template.get('outputs'))
        self.assertEqual(self.template['parameters']['settings']['type'], 'secureObject')
        self.assertEqual(self.template['parameters']['contact']['type'], 'secureObject')
        for reserved in ("prepare", "link"):
            with self.assertRaisesRegex(ValueError, 'notification phase'):
                self.phase(reserved)
        self.assertEqual(self.phase('live'), self.resources)
        self.assertEqual(set(self.modules), {'identities', 'pull', 'sender', 'network', 'state', 'job'})
        self.assertEqual(self.template['parameters']['senderSubnetId'], {'type': 'string'})
        self.assertEqual(self.modules['sender']['properties']['parameters']['senderSubnetId']['value'],
                         "[parameters('senderSubnetId')]")
        with self.assertRaisesRegex(ValueError, 'notification phase'):
            self.phase('other')

    def test_sender_receives_only_portal_resource_references_from_monitoring_targets(self):
        params = self.modules['sender']['properties']['parameters']
        self.assertEqual(params['tags']['value'], "[parameters('tags')]")
        required = {key: 'sample-' + key for key in (
            'gateway', 'firewall', 'apim', 'appi', 'workspace', 'auditPlatform', 'auditDocument',
            'certificateEnvironment', 'certificateJobName')}
        required['auditFoundry'] = ['sample-east', 'sample-west']
        optional = {'firewallEnvironment': 'sample-ca', 'firewallJobs': ['sample-one', 'sample-two'],
                    'payloadEventHub': 'sample-hub', 'payloadAppName': 'sample-payload',
                    'payloadIndexJobName': 'sample-index'}
        defaults = {key: [] if key == 'firewallJobs' else '' for key in optional}
        extra = {'gatewayPublicHost': 'gateway.example.com', 'portalPublicHost': 'portal.example.com',
                 'resourceGroups': ['sample-group'], 'url': 'https://example.invalid'}
        inputs = {'stem': 'sample', 'serviceGroupName': 'rg-sample-svc'}
        job_ids = {key: ('Microsoft.App/jobs', f'caj-sample-{suffix}')
                   for key, suffix in (('monitorJob', 'notify'), ('senderJob', 'mail'), ('watchJob', 'watch'))}
        for supplied in ({}, optional):
            with self.subTest(optional=bool(supplied)):
                reader = RuntimeExpression('[true()]', self.template['variables'])
                targets = {**required, **supplied, **extra, 'monitorJob': 'untrusted'}
                resources = reader.resolve(params['portalResources']['value'], {**inputs, 'targets': targets})
                self.assertEqual(resources, {**required, **defaults, **supplied, **job_ids})

    def test_four_identities_have_dedicated_group_tags_and_consumers(self):
        module = self.modules['identities']
        reader = RuntimeExpression('[true()]', self.template['variables'])
        inputs = {'stem': 'dev-sample', 'location': 'japaneast',
                  'tags': {'azd-product': 'sample', 'azd-env-name': 'dev', 'module': 'monitor'}}
        self.assertEqual(reader.resolve(module['resourceGroup'], inputs), 'rg-dev-sample-id')
        params = {key: reader.resolve(entry['value'], inputs)
                  for key, entry in module['properties']['parameters'].items()}
        self.assertEqual(params['tags'], {**inputs['tags'], 'module': 'id'})
        kind = 'Microsoft.ManagedIdentity/userAssignedIdentities'
        self.assertEqual(reader.resolve(self.template['variables']['monitorId'], inputs),
                         ('rg-dev-sample-id', kind, 'id-dev-sample-notify'))
        identities = module['properties']['template']
        child = RuntimeExpression('[true()]', identities.get('variables', {}))
        items = list(template_resources(identities))
        by_name = {child.resolve(item['name'], params): item for item in items}
        expected = {'monitor': 'notify', 'sender': 'notify-send',
                    'monitorPull': 'notify-pull', 'senderPull': 'mail-pull'}
        self.assertEqual(len(items), len(expected))
        self.assertEqual(set(identities['outputs']), set(expected))
        for purpose, suffix in expected.items():
            name = 'id-dev-sample-' + suffix
            item = by_name[name]
            self.assertEqual(item['type'], kind)
            self.assertEqual(child.resolve(item['location'], params), inputs['location'])
            self.assertEqual(child.resolve(item['tags'], params), params['tags'])
            output = identities['outputs'][purpose]['value']
            self.assertEqual(child.resolve(output['id'], params), (kind, name))
            for key in ('principalId',) if purpose.endswith('Pull') else ('principalId', 'clientId'):
                self.assertIn(item['name'][1:-1], output[key])
                self.assertTrue(output[key].endswith('.' + key + ']'))
        for deployment, field, output in (
                ('job', 'identity', 'monitor'), ('sender', 'senderIdentity', 'sender'),
                ('sender', 'monitorPrincipalId', 'monitor'), ('pull', 'pullIdentity', 'monitorPull'),
                ('sender', 'pullIdentity', 'senderPull')):
            reference = self.modules[deployment]['properties']['parameters'][field]['value']
            self.assertIn(module['name'][1:-1], reference)
            self.assertIn('.outputs.' + output + '.value', reference)

    def test_monitor_pull_grant_runs_in_parallel_with_sender_before_job(self):
        pull, sender, job, state = (self.modules[name] for name in ('pull', 'sender', 'job', 'state'))
        for module in (pull, sender):
            dependency, = module['dependsOn']
            self.assertIn(self.modules['identities']['name'][1:-1], dependency)
        for module in (pull, state):
            self.assertTrue(any(module['name'][1:-1] in item for item in job['dependsOn']))
            self.assertEqual(module['resourceGroup'], "[parameters('serviceGroupName')]")
        self.assertTrue(any(sender['name'][1:-1] in item for item in state['dependsOn']))
        self.assertNotIn('resourceGroup', job)
        self.assertNotIn('resourceGroup', sender)
        self.assertEqual(job['properties']['parameters']['environmentId']['value'], "[parameters('environmentId')]")
        self.assertEqual(pull['properties']['parameters']['registryName']['value'], "[parameters('registryName')]")
        identity = job['properties']['parameters']['pullIdentityId']['value']
        self.assertIn(pull['name'][1:-1], identity)
        self.assertIn('.outputs.pullIdentityId.value', identity)

    def test_service_names_are_stable_across_dns_validation_and_scoped_to_subscription(self):
        foundation = compile_bicep('infra/main.bicep')
        domain, = [r for r in template_resources(foundation) if "-notification-domain'" in r["name"]]
        link = compile_bicep('infra/modules/monitoring/notification-email-link.bicep')
        service, = [r for r in template_resources(link) if r["type"] == "Microsoft.Communication/communicationServices"]
        sender = self.modules["sender"]["properties"]["template"]
        grant, = [r for r in template_resources(sender) if "Microsoft.Communication/communicationServices" in r.get("scope", "")]
        max_stem = 'e' * ENVIRONMENT_NAME_MAX_LENGTH + '-' + 'p' * PRODUCT_NAME_MAX_LENGTH

        def names(stem, scope='synthetic-subscription'):
            settings = {"phase": "link", "domainName": "alerts.example.com", "dataLocation": "Japan"}
            params = {"stem": stem, "subscriptionScope": scope, "settings": settings}
            email = RuntimeExpression('[true()]', {**foundation["variables"], "stem": stem}).resolve(
                domain["properties"]["parameters"]["emailServiceName"]["value"], params)
            # 第05章の出力を接続コマンドに渡し、第08章の接続先と送信権限の対象を突き合わせる。
            prefix = f"/subscriptions/{scope}/resourceGroups/rg-{stem}-monitor/providers/"
            email_id = prefix + "Microsoft.Communication/emailServices/" + email
            domain_id = email_id + "/domains/" + settings["domainName"]
            env, product = stem.split("-", 1)
            ctx = Mock(config={"environmentName": env, "productName": product})
            ctx.verify_resource.side_effect = [
                {"properties": {"provisioningState": "Succeeded"}},
                {"id": domain_id, "name": settings["domainName"], "type": "Microsoft.Communication/emailServices/domains",
                 "location": "global", "tags": {"azd-env-name": env, "azd-product": product, "module": "monitor"},
                 "properties": {"provisioningState": "Succeeded", "domainManagement": "CustomerManaged",
                                "verificationStates": {key: {"status": "Verified"} for key in link_notification_domain.CHECKS}}},
            ]
            with patch.object(link_notification_domain.cleanup, "_notification_mail", return_value=[domain_id, email_id]):
                values, verified, linked = link_notification_domain._inspect(
                    ctx, prefix + f"Microsoft.Resources/deployments/{stem}-notification-", settings)
            self.assertEqual(verified, 4)
            self.assertFalse(linked)
            acs = RuntimeExpression('[true()]', link.get("variables", {})).resolve(service["name"], values)
            reader = RuntimeExpression('[true()]', sender["variables"])
            self.assertEqual(reader.resolve(grant["scope"], params), (service["type"], acs))
            self.assertEqual(reader.resolve(sender["variables"]["expectedDomain"], params),
                             ("Microsoft.Communication/emailServices/domains", email, settings["domainName"]))
            return email, acs

        for stem in ('dev-example', 'stg-example', 'prod-ex-ample', max_stem):
            with self.subTest(stem=stem):
                email, acs = names(stem)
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
        container, = self.worker['properties']['template']['containers']
        reader = RuntimeExpression('[true()]', self.job.get('variables', {}))
        targets = {'workspace': 'workspace-example', 'apimPremium': False}
        args = {'stem': 'sample', 'imageDigest': 'sha256:' + '0' * 64, 'registryServer': 'registry.example.com',
                'identity': {'clientId': '<JOB_CLIENT_ID>'}, 'targets': targets,
                'profile': 'dev', 'monitoringGroupName': 'group-example'}
        state = RuntimeExpression('[true()]', self.state.get('variables', {}))
        for key in ('stateUrl', 'outboxUrl'):
            source = self.modules['job']['properties']['parameters'][key]['value']
            self.assertIn(self.modules['state']['name'][1:-1], source)
            self.assertIn('.outputs.' + key + '.value', source)
            args[key] = state.resolve(self.state['outputs'][key]['value'], {'storageAccountName': 'example'})
        self.assertEqual(reader.resolve(container['image'], args),
                         'registry.example.com/notification-worker@' + args['imageDigest'])
        env = {v['name']: v for v in reader.resolve(container['env'], args)}
        self.assertEqual(env['NOTIFICATION_STATE_URL']['value'],
                         'https://example.blob.storage.example.com/notifications/state.json')
        self.assertEqual(env['AZURE_CLIENT_ID']['value'], '<JOB_CLIENT_ID>')
        self.assertEqual(json.loads(env['NOTIFICATION_TARGETS']['value']), targets)
        self.assertEqual(env['NOTIFICATION_MODE']['value'], 'monitor')
        self.assertEqual(env['NOTIFICATION_ENABLED']['value'], 'true')
        self.assertEqual(env['NOTIFICATION_OUTBOX_URL']['value'],
                         'https://example.blob.storage.example.com/notification-outbox/queue.json')
        self.assertFalse({'NOTIFICATION_ACS_HOST', 'NOTIFICATION_RECIPIENTS'} & set(env))

    def test_state_identity_and_pull_identity_are_isolated(self):
        container, = [r for r in self.grants if r['type'].endswith('/containers')]
        self.assertEqual(container['properties'], {'publicAccess': 'None'})
        grant, = [r for r in self.grants if 'Microsoft.Storage/' in r.get('scope', '')]
        self.assertIn("'default', 'notifications'", grant['scope'])
        self.assertEqual(grant['properties']['roleDefinitionId'], "[variables('stateRoleId')]")
        self.assertEqual(self.state['variables']['stateRoleId'],
                         "[resourceId('Microsoft.Authorization/roleDefinitions', "
                         "guid(resourceGroup().id, 'notification-outbox'))]")
        self.assertEqual(grant['properties']['principalId'], "[parameters('principalId')]")
        registry, = self.config['registries']
        self.assertEqual(registry, {'server': "[parameters('registryServer')]", 'identity': "[parameters('pullIdentityId')]"})
        assigned = self.worker['identity']['userAssignedIdentities']
        self.assertEqual(set(assigned), {"[format('{0}', parameters('pullIdentityId'))]",
                                         "[format('{0}', parameters('identity').id)]"})
        self.assertEqual(self.config['identitySettings'],
                         [{'identity': registry['identity'], 'lifecycle': 'None'},
                          {'identity': "[parameters('identity').id]", 'lifecycle': 'Main'}])

    def test_monitor_pull_grant_retains_identity_scope_and_repository(self):
        pull = self.modules['pull']['properties']['template']
        resources = pull['resources']
        self.assertEqual({k for k, r in resources.items() if not r.get('existing')}, {'pullGrant'})
        reader = RuntimeExpression('[true()]', pull['variables'], functions=pull['functions'])
        args = {'pullIdentity': {'id': 'sample-monitor-pull', 'principalId': '<MONITOR_PULL_PRINCIPAL_ID>'},
                'registryName': 'registryexample'}
        self.assertEqual(reader.resolve(pull['outputs']['pullIdentityId']['value'], args), 'sample-monitor-pull')
        grant = resources['pullGrant']
        self.assertEqual(reader.resolve(grant['scope'], args), ('Microsoft.ContainerRegistry/registries', 'registryexample'))
        sender = self.modules['sender']['properties']['template']
        delivery, = [r['properties']['template'] for r in template_resources(sender)
                     if r['type'] == 'Microsoft.Resources/deployments' and '-notification-outbox' in r['name']]
        self.assertEqual(pull['variables']['repositoryReaderRole'], delivery['variables']['repositoryReaderRole'])
        authorization = grant['properties']
        self.assertIn("variables('repositoryReaderRole')", authorization['roleDefinitionId'])
        self.assertEqual(authorization['conditionVersion'], '2.0')
        self.assertEqual(reader.resolve(authorization['principalId'], args), '<MONITOR_PULL_PRINCIPAL_ID>')
        condition = reader.resolve(authorization['condition'], {})
        self.assertEqual(condition.count('StringEqualsIgnoreCase'), 1)
        self.assertIn("StringEqualsIgnoreCase 'notification-worker'", condition)

    def test_metric_permissions_are_read_only_and_assigned_at_the_target(self):
        roles = [r['properties'] for r in self.resources if r['type'] == 'Microsoft.Authorization/roleDefinitions']
        self.assertEqual(len(roles), 3)
        self.assertEqual({p['actions'][0] for r in roles for p in r['permissions']},
                         {'Microsoft.Insights/Components/CurrentBillingFeatures/Read', 'Microsoft.Insights/Metrics/Read',
                          'Microsoft.AlertsManagement/alerts/read'})
        alert_reader, = [r for r in self.resources if r['type'].endswith('/roleAssignments') and
                         'notification-alert-reader' in r['properties']['roleDefinitionId']]
        self.assertIn('Microsoft.OperationalInsights/workspaces', alert_reader['scope'])
        self.assertIn("parameters('targets').workspace", alert_reader['scope'])
        self.assertIn(".outputs.monitor.value.principalId", alert_reader['properties']['principalId'])
        self.assertIn("variables('monitorId')", alert_reader['name'])
        for role in roles:
            permission, = role['permissions']
            self.assertEqual(list(permission), ['actions'])
            self.assertEqual(len(permission['actions']), 1)
        bindings = list(template_resources(self.modules['network']['properties']['template']))
        self.assertEqual({r['scope'].split("'")[1] for r in bindings if r['type'].endswith('/roleAssignments')},
                         {'Microsoft.Network/applicationGateways', 'Microsoft.Network/azureFirewalls'})
        apim, = [r for r in self.grants if 'Microsoft.ApiManagement/service' in r.get('scope', '')]
        self.assertEqual(apim['condition'], "[parameters('apimPremium')]")
        self.assertEqual(self.modules['state']['properties']['parameters']['apimPremium']['value'],
                         "[parameters('targets').apimPremium]")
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
            for firewall in ('', 'environment-example'):
                reader = RuntimeExpression('[true()]', self.template['variables'])
                targets = {'payloadEventHub': payload, 'firewallEnvironment': firewall}
                condition = reader.resolve(logs['condition'], {'targets': targets})
                expected = standard | ({'AGWAccessLogs', 'AZMSArchiveLogs'} if payload else set())
                if firewall:
                    expected.add('ContainerAppSystemLogs')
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
                       'JobName =~ "caj-sample-notify"', 'JobName startswith "caj-sample-notify-"',
                       'notification-worker:healthy', 'notification-worker:failed', 'Failed > 0 or Healthy == 0'):
            self.assertIn(clause, condition['query'])
        self.assertEqual(props['actions'], {'actionGroups': []})
