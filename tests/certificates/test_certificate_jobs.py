"""B2の配備順序、曖昧な開始応答の再照合、非公開結果取得の回帰。"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import tempfile
from unittest import TestCase, mock
import uuid

from deployment.helpers import build_worker, certificate_image, certificate_jobs as jobs
from tests.support.build_worker_fixtures import BuildArm, registry
from deployment.helpers.paths import LocalPaths


def synthetic_id(index):
    return str(uuid.UUID(int=index))


def arm(status, value=None, **headers):
    return {'statusCode': status, 'body': value or {}, 'headers': headers}


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class CertificateJobTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = LocalPaths(Path(temporary.name).resolve(), 'test')
        self.workspace.ensure()
        dns_subscription = synthetic_id(17)
        validation_zone_id = (f'/subscriptions/{dns_subscription}'
                              '/resourceGroups/rg-fixture-dns/providers/Microsoft.Network/dnszones/acme.example.com')
        self.config = {'subscriptionId': synthetic_id(7), 'tenantId': synthetic_id(8),
                       'location': 'testregion', 'resourceStem': 'fixture', 'productName': 'fixture', 'environmentName': 'test',
                       'tags': {}, 'resourceGroupNames': {'svc': 'rg-fixture-svc', 'maint': 'rg-fixture-maint',
                                                        'nw': 'rg-fixture-nw', 'id': 'rg-fixture-id'},
                       'certificate': {'certificateName': 'public-tls', 'contactEmail': 'build@example.com',
                                       'azureDnsSubscriptionId': dns_subscription,
                                       'azureDnsValidationZoneResourceId': validation_zone_id,
                                       'azureDnsChallengeAliases': {'gateway': 'gateway.acme.example.com',
                                                                    'portal': 'portal.acme.example.com'}},
                       'gateway': {'publicHostName': 'gateway.example.com'},
                       'portal': {'publicHostName': 'portal.example.com'}}
        self.subscription = '/subscriptions/' + self.config['subscriptionId']
        svc = self.subscription + '/resourceGroups/rg-fixture-svc'
        self.vm = self.subscription + '/resourceGroups/rg-fixture-maint/providers/Microsoft.Compute/virtualMachines/vm-fixture-management'
        env = svc + '/providers/Microsoft.App/managedEnvironments/cae-fixture-certificate'
        registry = svc + '/providers/Microsoft.ContainerRegistry/registries/crfixtureapp'
        storage_name, vault_name = 'stfixturecert', 'kv-fixture-tls'
        storage = svc + '/providers/Microsoft.Storage/storageAccounts/' + storage_name
        self.vault_origin = f'https://{vault_name}.vault.azure.net'
        id_scope = svc + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/'
        self.config['certificate']['azureDnsManagedIdentityResourceId'] = id_scope + 'dns'
        bootstrap = {'resourceGroup': 'rg-fixture-svc', 'location': 'testregion',
                     'environmentId': env, 'environmentName': 'cae-fixture-certificate',
                     'registryId': registry, 'registryName': 'crfixtureapp', 'registryServer': 'crfixtureapp.azurecr.io',
                     'jobName': 'caj-fixture-tls',
                     'receiptContainerName': 'certificate-jobs', 'storageAccountName': storage_name,
                     'storageAccountId': storage, 'storageUrl': f'https://{storage_name}.blob.core.windows.net',
                     'certificateVaultName': vault_name,
                     'certificateSecretUri': self.vault_origin + '/secrets/public-tls',
                     'imageDigest': 'sha256:' + 'd' * 64}
        bootstrap['jobPlan'] = {**{key: bootstrap[key] for key in ('location', 'environmentId',
                              'registryServer', 'jobName', 'storageUrl', 'receiptContainerName')},
                              'tags': {}, 'pullIdentityId': id_scope + 'pull',
                              'tlsIdentity': {'id': id_scope + 'tls', 'clientId': synthetic_id(1)},
                              'dnsIdentityId': id_scope + 'dns', 'dnsClientId': synthetic_id(3),
                              'tlsConfig': {'keyVaultName': vault_name, 'certificateName': 'public-tls',
                                            'azureDnsSubscriptionId': dns_subscription,
                                            'azureDnsManagedIdentityResourceId': id_scope + 'dns',
                                            'azureDnsValidationZoneResourceId': validation_zone_id,
                                            'azureDnsChallengeAliases': {'gateway.example.com': 'gateway.acme.example.com',
                                                                         'portal.example.com': 'portal.acme.example.com'}}}
        self.outputs = {'certificateBootstrap': bootstrap}
        self.target = jobs._targets(self.config, self.outputs)
        self.job = self.target['tlsJobId']
        self.image = jobs._job_image(self.target, bootstrap['imageDigest'])
        self.exec = self.job + '/executions/caj-fixture-tls-repeat'
        self.time = Clock()

    @staticmethod
    def save(path, state):
        if not path.exists():
            from deployment.helpers.private_permissions import protect_new_path
            path.touch(mode=0o600)
            protect_new_path(path)
        path.write_text(json.dumps(state), encoding='utf-8')

    def job_definition(self):
        plan = self.target['jobPlan']
        runtime = plan['tlsIdentity']
        identity = {plan['pullIdentityId']: 'None', runtime['id']: 'Main', plan['dnsIdentityId']: 'Main'}
        environment = {'CERTIFICATE_MODE': 'tls', 'CERTIFICATE_ACTION': 'renew',
                       'CERTIFICATE_STORAGE_URL': self.target['storageUrl'], 'CERTIFICATE_STORAGE_AUDIENCE': jobs.STORAGE_AUDIENCE,
                       'CERTIFICATE_RECEIPT_CONTAINER': self.target['receiptContainerName'],
                       'CERTIFICATE_CONFIG_JSON': json.dumps(plan['tlsConfig']), 'CERTIFICATE_CLIENT_ID': runtime['clientId'],
                       'CERTIFICATE_DNS_CLIENT_ID': plan['dnsClientId']}
        items = [{'name': name, 'value': value} for name, value in environment.items()]
        items.append({'name': 'CERTIFICATE_ACCOUNT_EMAIL', 'secretRef': 'acme-account-contact'})
        return {'id': self.target['tlsJobId'], 'identity': {'type': 'UserAssigned', 'userAssignedIdentities': dict.fromkeys(identity, {})},
                'properties': {'environmentId': self.target['environmentId'], 'provisioningState': 'Succeeded',
                    'configuration': {'triggerType': 'Schedule', 'registries': [
                        {'server': self.target['registryServer'], 'identity': plan['pullIdentityId']}],
                        'identitySettings': [{'identity': key, 'lifecycle': phase} for key, phase in identity.items()]},
                    'template': {'containers': [{'name': 'certificate-worker', 'image': self.image, 'env': items}]}}}

    def receipt(self, attempt, *, dns_names=None):
        der = b'0' + b'z' * 200
        return {'attemptId': attempt, 'mode': 'tls', 'action': 'initial',
                'result': {'certificateId': self.vault_origin + '/certificates/public-tls/' + 'c' * 32,
                           'secretId': self.target['certificateSecretUri'] + '/' + 'c' * 32,
                           'certificateThumbprint': hashlib.sha1(der).hexdigest(), 'notBefore': 1,
                           'expires': 4102444800, 'publicCertificate': base64.b64encode(der).decode(),
                           'dnsNames': dns_names or ['*.example.com']}}

    def test_lost_start_response_adopts_only_matching_attempt(self):
        transport = mock.Mock()
        sent = {}
        calls = []
        def request(method, path, body=None):
            calls.append((method, path))
            if method == 'POST':
                sent.update(body)
                raise TimeoutError()
            if '/executions' not in path:
                return arm(200, self.job_definition())
            exact = {'name': self.exec.rsplit('/', 1)[-1],
                     'properties': {'template': sent, 'status': 'Succeeded'}}
            other = {'id': self.job + '/executions/different',
                     'properties': {'template': self.job_definition()['properties']['template'], 'status': 'Succeeded'}}
            return arm(200, {'value': [other, exact]}) if '/executions?' in path else arm(200, exact)
        transport.request.side_effect = request
        with mock.patch.object(jobs, 'read_private_receipt', side_effect=lambda _config, _target, _transport, record, *_args, **_kw: self.receipt(record['attemptId'])):
            result = jobs.run_certificate_action(self.config, self.outputs, transport, self.save, workspace=self.workspace,
                mode='tls', action='initial', monotonic=self.time, sleep=self.time.sleep, timeout=20, operation_id='a' * 32)
            saved = json.loads((self.workspace.state / 'certificate-job-tls-initial.json').read_text())
            self.assertEqual(saved['executionId'], self.exec)
            self.assertEqual(result, self.receipt(saved['attemptId'])['result'])
            before = len(calls)
            jobs.run_certificate_action(self.config, self.outputs, transport, self.save, workspace=self.workspace,
                mode='tls', action='initial', monotonic=self.time, sleep=self.time.sleep, timeout=20, operation_id='a' * 32)
            self.assertEqual(len(calls), before)
        self.assertEqual(sum(method == 'POST' for method, _ in calls), 1)

    def test_accepted_is_not_success_and_opaque_location_not_followed(self):
        transport = mock.Mock()
        transport.request.return_value = arm(200, {'value': []})
        with self.assertRaisesRegex(ValueError, 'remains unconfirmed'):
            jobs.wait_execution(transport, {'jobId': self.job, 'image': self.image, 'attemptId': 'a' * 32}, mock.Mock(),
                first_response=arm(202, Location='https://foreign.example.com/executions/unknown', **{'Retry-After': '3'}),
                monotonic=self.time, sleep=self.time.sleep, timeout=12)
        self.assertTrue(all(call.args[:2] == ('GET', self.job + '/executions?api-version=' + jobs.APP_API)
                            for call in transport.request.call_args_list))

    def test_name_and_id_must_describe_the_same_execution_within_the_job(self):
        name = self.exec.rsplit('/', 1)[-1]
        self.assertEqual(jobs._response_execution_id({'name': name}, self.job), self.exec)
        self.assertEqual(jobs._response_execution_id({'id': self.exec, 'name': name}, self.job), self.exec)
        for fields in ({'id': self.exec, 'name': 'another-run'},
                       {'id': self.job.rsplit('/', 1)[0] + '/different-job/executions/' + name, 'name': name},
                       {'id': None, 'name': name}, {'name': '../another-run'}):
            self.assertIsNone(jobs._response_execution_id(fields, self.job))

    def test_name_only_get_requires_exact_nonce_and_digest_before_recording_terminal_status(self):
        transport = mock.Mock()
        attempt = 'a' * 32
        name = self.exec.rsplit('/', 1)[-1]
        record = {'jobId': self.job, 'image': self.image, 'attemptId': attempt,
                  'executionId': self.exec, 'status': 'requested'}
        template = {'containers': [{'image': self.image,
                                   'env': [{'name': 'CERTIFICATE_ATTEMPT_ID', 'value': 'b' * 32}]}]}
        reply = {'name': name, 'properties': {'template': template, 'status': 'Failed'}}
        transport.request.return_value = arm(200, reply)
        with self.assertRaisesRegex(ValueError, 'does not match'):
            jobs.wait_execution(transport, record, mock.Mock(), monotonic=self.time,
                                sleep=self.time.sleep, timeout=10)
        self.assertEqual(record['status'], 'requested')
        template['containers'][0]['env'][0]['value'] = attempt
        with self.assertRaisesRegex(ValueError, 'identified certificate job execution failed'):
            jobs.wait_execution(transport, record, mock.Mock(), monotonic=self.time,
                                sleep=self.time.sleep, timeout=10)
        self.assertEqual(record['status'], 'failed')

    def test_unknown_start_remains_nonreplayable_on_explicit_retry(self):
        transport = mock.Mock()
        def request(method, path, body=None):
            if method == 'POST':
                raise TimeoutError()
            if '/executions?' in path:
                return arm(200, {'value': []})
            return arm(200, self.job_definition())
        transport.request.side_effect = request
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, 'remains unconfirmed'):
                jobs.run_certificate_action(self.config, self.outputs, transport, self.save,
                                            workspace=self.workspace, mode='tls', action='initial',
                                            monotonic=self.time, sleep=self.time.sleep, timeout=5,
                                            retry_failed=True)
        self.assertEqual(sum(call.args[0] == 'POST' for call in transport.request.call_args_list), 1)

    def test_template_rejects_mismatch_and_leaf_hostnames_are_verified(self):
        changed = self.job_definition()
        changed['identity']['userAssignedIdentities']['/a/different/identity'] = {}
        with self.assertRaisesRegex(ValueError, 'configuration differs'):
            jobs._template(changed, self.target, 'initial', {}, 'a' * 32, self.image)
        with self.assertRaisesRegex(ValueError, 'does not attest'):
            jobs._result(self.config, self.target, 'tls', 'initial', 'a' * 32,
                         self.receipt('a' * 32, dns_names=['gateway.example.com']), now=12)

    def test_tls_job_rejects_a_different_worker_vault_or_certificate_before_start(self):
        settings = self.outputs['certificateBootstrap']['jobPlan']['tlsConfig']
        for key, value in (('keyVaultName', 'kv-fixture'), ('certificateName', 'different-certificate')):
            transport, save = mock.Mock(), mock.Mock()
            with self.subTest(setting=key), mock.patch.dict(settings, {key: value}), \
                    self.assertRaisesRegex(ValueError, 'certificate job outputs differ'):
                jobs.run_certificate_action(self.config, self.outputs, transport, save,
                    workspace=self.workspace, mode='tls', action='renew')
            transport.request.assert_not_called()
            save.assert_not_called()

    def test_tls_job_rejects_mismatched_dns_configuration_before_start(self):
        settings = self.outputs['certificateBootstrap']['jobPlan']['tlsConfig']
        for key, value in (
                ('azureDnsSubscriptionId', synthetic_id(18)),
                ('azureDnsManagedIdentityResourceId', settings['azureDnsManagedIdentityResourceId'] + '-other'),
                ('azureDnsValidationZoneResourceId', settings['azureDnsValidationZoneResourceId']
                 .replace('acme.example.com', 'another.example.com')),
                ('azureDnsChallengeAliases', {'gateway.example.com': 'portal.acme.example.com',
                                              'portal.example.com': 'gateway.acme.example.com'})):
            transport, save = mock.Mock(), mock.Mock()
            with self.subTest(setting=key), mock.patch.dict(settings, {key: value}), \
                    self.assertRaisesRegex(ValueError, 'certificate job outputs differ'):
                jobs.run_certificate_action(self.config, self.outputs, transport, save,
                    workspace=self.workspace, mode='tls', action='renew')
            transport.request.assert_not_called()
            save.assert_not_called()

    def test_tls_job_rejects_bootstrap_bound_consistently_to_the_business_vault(self):
        bootstrap = self.outputs['certificateBootstrap']
        vault_name = 'kv-fixture'
        bootstrap['certificateVaultName'] = vault_name
        bootstrap['certificateSecretUri'] = f'https://{vault_name}.vault.azure.net/secrets/public-tls'
        bootstrap['jobPlan']['tlsConfig']['keyVaultName'] = vault_name
        transport, save = mock.Mock(), mock.Mock()
        with self.assertRaisesRegex(ValueError, 'certificate job outputs differ'):
            jobs.run_certificate_action(self.config, self.outputs, transport, save,
                workspace=self.workspace, mode='tls', action='renew')
        transport.request.assert_not_called()
        save.assert_not_called()

    def test_private_receipt_chunks_are_bound_and_worker_is_removed(self):
        container = self.target['receiptContainerName']
        payload = self.receipt('a' * 32)
        payload['result']['publicCertificate'] += 'A' * 3500
        encoded = json.dumps(payload).encode()
        scope = self.target['storageAccountId'] + '/blobServices/default/containers/' + container
        targets = certificate_image.targets(self.config, {'outputs': self.outputs})

        class Transport(BuildArm):
            def request(inner, method, path, body=None):
                response = super().request(method, path, body)
                resource = path.split('?', 1)[0]
                if method == 'PUT' and '/runCommands/receipt-' in resource:
                    offset = int(resource.rsplit('-', 1)[1], 16)
                    script = body['properties']['source']['script']
                    self.assertIn(json.dumps(container), script)
                    identity_id = next(key for key in inner.present if '/userAssignedIdentities/' in key)
                    self.assertIn(json.dumps(identity_id), script)
                    self.assertIn("'msi_res_id': identity_id", script)
                    result = jobs.VM_RESULT + json.dumps({'offset': offset, 'length': len(encoded),
                        'chunk': base64.b64encode(encoded[offset:offset + 1800]).decode(),
                        'sha256': hashlib.sha256(encoded).hexdigest()})
                    inner.resources[resource]['properties']['instanceView']['output'] = result
                return response

        transport = Transport(self.config, targets, 'b' * 64, certificate_image.MARKER)
        with mock.patch.object(build_worker, '_key', return_value='synthetic-public-key'):
            self.assertEqual(jobs.read_private_receipt(self.config, self.target, transport,
                {'mode': 'tls', 'attemptId': 'a' * 32}, mock.Mock(), monotonic=self.time, sleep=self.time.sleep), payload)
        role_path, assignment = next((path, body['properties']) for method, path, body in transport.calls
                                     if method == 'PUT' and '/roleAssignments/' in path)
        self.assertTrue(role_path.startswith(scope + '/providers/Microsoft.Authorization/roleAssignments/'))
        self.assertIn("receipts/" + "a" * 32 + ".json", assignment['condition'])
        self.assertIn("!(SubOperationMatches{'Blob.List'})", assignment['condition'])
        self.assertTrue(assignment['roleDefinitionId'].endswith('/' + build_worker.BLOB_READER))
        self.assertFalse(transport.present)
        self.assertNotIn(self.vm, {path.split('?', 1)[0] for _, path, _ in transport.calls})

    def test_start_projects_the_execution_template_from_the_azure_job_definition(self):
        job = self.job_definition()
        source = job['properties']['template']
        source.update(volumes=[], initContainers=None)
        worker = source['containers'][0]
        worker.update(probes=[], volumeMounts=None, resources={'cpu': 1, 'memory': '2Gi', 'ephemeralStorage': ''})
        original = json.loads(json.dumps(job))

        payload = jobs._template(job, self.target, 'initial', {}, 'a' * 32, self.image)

        self.assertEqual(job, original)
        self.assertEqual(set(payload), {'containers'})
        execution = payload['containers'][0]
        self.assertEqual(set(execution), {'name', 'image', 'env', 'resources'})
        self.assertEqual(execution['resources'], {'cpu': 1, 'memory': '2Gi'})
        self.assertIn({'name': 'CERTIFICATE_ACCOUNT_EMAIL', 'secretRef': 'acme-account-contact'}, execution['env'])
        self.assertIn({'name': 'CERTIFICATE_ACTION', 'value': 'initial'}, execution['env'])
        self.assertIn({'name': 'CERTIFICATE_ATTEMPT_ID', 'value': 'a' * 32}, execution['env'])

    def test_tls_execution_rejects_an_unrelated_receipt_container(self):
        job = self.job_definition()
        jobs._template(job, self.target, 'initial', {}, 'a' * 32, self.image)
        containers = job['properties']['template']['containers']
        receipt = next(item for item in containers[0]['env'] if item['name'] == 'CERTIFICATE_RECEIPT_CONTAINER')
        receipt['value'] = 'unrelated-container'
        with self.assertRaisesRegex(ValueError, 'runtime environment differs'):
            jobs._template(job, self.target, 'initial', {}, 'a' * 32, self.image)

    def test_private_registry_requirements_are_verified_without_enabling_bypass(self):
        targets = certificate_image.targets(self.config, {'outputs': self.outputs})
        value = registry(targets)
        certificate_image.ensure_private_registry(value)
        for key, setting in (('networkRuleBypassOptions', 'AzureServices'),
                             ('roleAssignmentMode', 'LegacyRegistryPermissions')):
            with self.subTest(key=key):
                original = value['properties'][key]
                value['properties'][key] = setting
                with self.assertRaisesRegex(ValueError, 'private registry requires'):
                    certificate_image.ensure_private_registry(value)
                value['properties'][key] = original

    def test_initial_orchestration_deploys_only_after_private_image_is_approved(self):
        with mock.patch.object(certificate_image, 'build_or_reuse', return_value='sha256:' + 'd' * 64) as build, \
             mock.patch.object(jobs, 'deploy_jobs') as deploy, \
             mock.patch.object(jobs, 'run_certificate_action', return_value={'tls': True}) as run:
            root = mock.Mock()
            root.attach_mock(build, 'build')
            root.attach_mock(deploy, 'deploy')
            root.attach_mock(run, 'action')
            result = jobs.complete_initial_certificates(self.config, self.outputs, mock.Mock(), self.save,
                                                        workspace=self.workspace)
        self.assertEqual([call[0] for call in root.mock_calls], ['build', 'deploy', 'action'])
        self.assertEqual(deploy.call_args.kwargs['account_email'], 'build@example.com')
        self.assertEqual(result, {'tls': {'tls': True}, 'imageDigest': 'sha256:' + 'd' * 64})
