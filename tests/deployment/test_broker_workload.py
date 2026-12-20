"""合成 ARM 応答で Broker 保守前後の照合と異常時の停止を確認する。"""

import copy
import unittest

from deployment.helpers.broker_workload import verify_workload


CONFIG = {
    'subscriptionId': '<SYNTHETIC_SUBSCRIPTION_ID>',
    'resourceStem': 'synthetic',
    'resourceGroupNames': {'svc': 'synthetic-services'},
}
REGISTRY = 'acrsynthetic'
IMAGE = REGISTRY + '.azurecr.io/credential-broker@sha256:' + 'a' * 64
REVISION = 'ca-synthetic-credentials--new'


def _fixture():
    scope = ('/subscriptions/<SYNTHETIC_SUBSCRIPTION_ID>/resourceGroups/'
             'synthetic-services/providers/Microsoft.App/')
    app_id = scope + 'containerApps/ca-synthetic-credentials'
    probes = [
        {'type': kind, 'httpGet': {'port': 8000, 'scheme': 'HTTP', 'path': path}}
        for kind, path in (
            ('Startup', '/health/pii-masking-v2'),
            ('Readiness', '/health/gateway-caller-v1'),
            ('Liveness', '/health/gateway-caller-v1'),
        )
    ]
    container = {'name': 'credential-broker', 'image': IMAGE, 'probes': probes}
    resources = {
        'app': {'id': app_id, 'properties': {
            'provisioningState': 'Succeeded',
            'latestRevisionName': REVISION, 'latestReadyRevisionName': REVISION,
            'template': {'containers': [container], 'scale': {'minReplicas': 2}},
        }},
        'revision': {'id': app_id + '/revisions/' + REVISION, 'properties': {
            'active': True, 'healthState': 'Healthy', 'trafficWeight': 100,
            'provisioningState': 'Provisioned', 'runningState': 'Running',
            'template': {'containers': [copy.deepcopy(container)]},
        }},
    }
    parameters = {'registryName': REGISTRY}
    for role, suffix, trigger, args in (
            ('schema', 'schema', 'Manual', ['migrate']),
            ('reconcile', 'recon', 'Schedule', ['reconcile', '--execute'])):
        identity_id = '/synthetic/identities/' + role
        parameters[role + 'Identity'] = {'id': identity_id}
        configuration = {'triggerType': trigger}
        if role == 'reconcile':
            configuration['scheduleTriggerConfig'] = {
                'cronExpression': '17 * * * *',
            }
        resources[role] = {
            'id': scope + 'jobs/caj-synthetic-' + suffix,
            'identity': {'type': 'UserAssigned',
                         'userAssignedIdentities': {identity_id.upper(): {}}},
            'properties': {
                'provisioningState': 'Succeeded',
                'configuration': configuration,
                'template': {'containers': [{
                    'name': role, 'image': IMAGE,
                    'command': ['python', '-m', 'credential_broker.cli'],
                    'args': args,
                }]},
            },
        }
    snapshot = {
        body['id'] + '?api-version=2025-01-01': {'statusCode': 200, 'body': body}
        for body in resources.values()
    }
    return {'snapshot': snapshot, 'parameters': parameters}, resources


def _container(resource):
    return resource['properties']['template']['containers'][0]


class BrokerWorkloadTests(unittest.TestCase):
    """単独更新で維持するイメージ・稼働状態・ジョブ契約を確認する。"""

    def test_matching_release_is_read_only_and_requires_a_new_revision(self):
        plan, resources = _fixture()
        resources['revision']['id'] = resources['revision']['id'].upper()
        _container(resources['revision'])['probes'].reverse()
        original = copy.deepcopy(plan)
        self.assertEqual(verify_workload(CONFIG, plan, IMAGE), REVISION)
        self.assertEqual(verify_workload(
            CONFIG, plan, IMAGE, previous_revision='old'), REVISION)
        for previous in (REVISION, REVISION.upper()):
            with self.subTest(previous=previous), self.assertRaises(ValueError):
                verify_workload(CONFIG, plan, IMAGE, previous_revision=previous)
        self.assertEqual(plan, original)

    def test_matching_tags_or_a_different_registry_are_not_a_release(self):
        for image in (IMAGE.partition('@')[0] + ':latest',
                      IMAGE.replace(REGISTRY, 'syntheticother')):
            with self.subTest(image=image):
                plan, resources = _fixture()
                for resource in resources.values():
                    _container(resource)['image'] = image
                with self.assertRaises(ValueError):
                    verify_workload(CONFIG, plan, image)

    def test_each_response_must_identify_the_resource_and_release(self):
        for role in ('app', 'revision', 'schema', 'reconcile'):
            for field in ('id', 'image', 'additional-container'):
                with self.subTest(role=role, field=field):
                    plan, resources = _fixture()
                    body = resources[role]
                    if field == 'id':
                        body['id'] += '/unexpected'
                    elif field == 'image':
                        _container(body)['image'] = IMAGE[:-1] + 'b'
                    else:
                        body['properties']['template']['containers'].append({})
                    with self.assertRaises(ValueError):
                        verify_workload(CONFIG, plan, IMAGE)

    def test_requires_healthy_active_latest_revision_with_full_traffic(self):
        for key, value in (
                ('active', False), ('healthState', 'Unhealthy'),
                ('provisioningState', 'Provisioning'), ('runningState', 'Stopped'),
                ('trafficWeight', 99), ('trafficWeight', None),
                ('latestReadyRevisionName', 'old')):
            with self.subTest(key=key, value=value):
                plan, resources = _fixture()
                role = 'app' if key == 'latestReadyRevisionName' else 'revision'
                resources[role]['properties'][key] = value
                with self.assertRaises(ValueError):
                    verify_workload(CONFIG, plan, IMAGE)

    def test_every_probe_must_be_present_once_and_point_to_its_endpoint(self):
        for role in ('app', 'revision'):
            for index, field, value in (
                    (0, 'path', '/health/pii-masking-v1'),
                    (1, 'port', 8080), (2, 'scheme', 'HTTPS'),
                    (2, 'type', 'Readiness')):
                with self.subTest(role=role, field=field):
                    plan, resources = _fixture()
                    probe = _container(resources[role])['probes'][index]
                    target = probe if field == 'type' else probe['httpGet']
                    target[field] = value
                    with self.assertRaises(ValueError):
                        verify_workload(CONFIG, plan, IMAGE)

    def test_job_must_keep_its_identity_schedule_and_command(self):
        for role in ('schema', 'reconcile'):
            for field in ('type', 'userAssignedIdentities', 'provisioningState',
                          'triggerType', 'command', 'args'):
                with self.subTest(role=role, field=field):
                    plan, resources = _fixture()
                    job = resources[role]
                    props = job['properties']
                    if field == 'userAssignedIdentities':
                        other = 'schema' if role == 'reconcile' else 'reconcile'
                        job['identity'] = resources[other]['identity']
                    elif field == 'type':
                        job['identity'][field] = 'SystemAssigned,UserAssigned'
                    elif field == 'provisioningState':
                        props[field] = 'Failed'
                    elif field == 'triggerType':
                        props['configuration'][field] = 'Event'
                    else:
                        _container(job)[field] = []
                    with self.assertRaises(ValueError):
                        verify_workload(CONFIG, plan, IMAGE)
        plan, resources = _fixture()
        cfg = resources['reconcile']['properties']['configuration']
        cfg['scheduleTriggerConfig']['cronExpression'] = '* * * * *'
        with self.assertRaises(ValueError):
            verify_workload(CONFIG, plan, IMAGE)

    def test_incomplete_responses_fail_without_displaying_input(self):
        for response in (
                None, {'statusCode': 404},
                {'statusCode': 200, 'body': 'synthetic-data'}):
            with self.subTest(response=response):
                plan, _ = _fixture()
                snapshot = plan['snapshot']
                snapshot[next(iter(snapshot))] = response
                with self.assertRaises(ValueError) as raised:
                    verify_workload(CONFIG, plan, IMAGE)
                self.assertNotIn('synthetic', str(raised.exception))
