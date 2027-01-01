"""Credential Broker の保守前後に、既存のアプリと両 Job を照合する。"""

import re

from .credential_pools import resource_names


_PROBES = {
    'Startup': '/health/gateway-caller-v1',
    'Readiness': '/health/gateway-caller-v1',
    'Liveness': '/health/gateway-caller-v1',
}


def _resource(snapshot, resource_id):
    # ARM の応答はリソース ID の大文字・小文字が要求時と異なることがある。
    target = resource_id.casefold()
    responses = [
        value for path, value in snapshot.items()
        if path.partition('?')[0].casefold() == target
    ]
    if (len(responses) != 1 or responses[0]['statusCode'] != 200
            or responses[0]['body']['id'].casefold() != target):
        raise ValueError('Broker resource identity could not be verified')
    return responses[0]['body']


def _container(properties, name, image):
    template = properties['template']
    containers = template['containers']
    if (not isinstance(containers, list) or len(containers) != 1
            or template.get('initContainers')
            or containers[0]['name'] != name
            or containers[0]['image'] != image):
        raise ValueError('Broker container or image differs from the release')
    return containers[0]


def _verify_probes(properties, image):
    probes = _container(properties, 'credential-broker', image)['probes']
    if (not isinstance(probes, list) or len(probes) != len(_PROBES)
            or {probe['type'] for probe in probes} != _PROBES.keys()):
        raise ValueError('Broker health probes are missing or duplicated')
    for probe in probes:
        http = probe['httpGet']
        if (http['path'] != _PROBES[probe['type']] or http['port'] != 8000
                or http['scheme'] != 'HTTP'):
            raise ValueError('Broker health probe target differs')


def _verify_job(job, expected_id, image, *, schema):
    properties = job['properties']
    configuration = properties['configuration']
    identity = job['identity']
    assigned = identity['userAssignedIdentities']
    if (properties['provisioningState'] != 'Succeeded'
            or identity['type'] != 'UserAssigned'
            or not isinstance(assigned, dict) or len(assigned) != 1
            or next(iter(assigned)).casefold() != expected_id.casefold()):
        raise ValueError('Broker job provisioning or identity differs')
    name = 'schema' if schema else 'reconcile'
    container = _container(properties, name, image)
    args = ['migrate'] if schema else ['reconcile', '--execute']
    trigger = 'Manual' if schema else 'Schedule'
    if (container['command'] != ['python', '-m', 'credential_broker.cli']
            or container['args'] != args
            or configuration['triggerType'] != trigger):
        raise ValueError('Broker job command or trigger differs')
    if not schema:
        schedule = configuration['scheduleTriggerConfig']
        if schedule['cronExpression'] != '17 * * * *':
            raise ValueError('Broker reconciliation schedule differs')


def verify_workload(config: dict, plan: dict, expected_image: str, *,
                    previous_revision: str | None = None, job_images: dict | None = None) -> str:
    """基盤照合済みの計画から、全トラフィックを受ける正常な版の名前を返す。

    prepare_broker_only_update が取得した ARM 応答だけを使う。
    更新後は更新前の版を previous_revision に指定し、旧版への配信継続を
    拒否する。中断した更新の再開時だけ、照合済みの各 Job のイメージを指定する。
    """
    try:
        names = resource_names(config)
        scope = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/"
                 f"{config['resourceGroupNames']['svc']}/providers/Microsoft.App/")
        snapshot = plan['snapshot']
        parameters = plan['parameters']
        registry = parameters['registryName'] + '.azurecr.io/credential-broker@'
        if not re.fullmatch(re.escape(registry) + r'sha256:[a-f0-9]{64}',
                            expected_image):
            raise ValueError('Broker image must use the selected ACR digest')

        app_id = scope + 'containerApps/' + names['application']
        app = _resource(snapshot, app_id)['properties']
        revision = app['latestRevisionName']
        if (not re.fullmatch(r'[A-Za-z0-9-]+', revision)
                or app['latestReadyRevisionName'] != revision
                or (previous_revision is not None
                    and revision.casefold() == previous_revision.casefold())):
            raise ValueError('The expected Broker revision is not ready')
        _verify_probes(app, expected_image)
        revision_id = app_id + '/revisions/' + revision
        ready = _resource(snapshot, revision_id)['properties']
        if (ready['active'] is not True
                or ready['healthState'] != 'Healthy'
                or ready['provisioningState'] != 'Provisioned'
                or ready['runningState'] != 'Running'
                or ready['trafficWeight'] != 100):
            raise ValueError('Broker revision is unhealthy or lacks full traffic')
        # 稼働版にはアプリと異なる既定値が含まれるため、必要な項目で照合する。
        _verify_probes(ready, expected_image)

        for role in ('schema', 'reconcile'):
            job_id = scope + 'jobs/' + names[role + 'Job']
            identity_id = parameters[role + 'Identity']['id']
            image = expected_image if job_images is None else job_images[role + 'Job']
            if not re.fullmatch(re.escape(registry) + r'sha256:[a-f0-9]{64}', image):
                raise ValueError('Job image must use the selected ACR digest')
            _verify_job(_resource(snapshot, job_id), identity_id, image, schema=role == 'schema')
        return revision
    except (KeyError, TypeError, AttributeError):
        # キー欠落などの元例外には要求先や応答内容が含まれ得る。
        raise ValueError('Incomplete Broker workload snapshot') from None
