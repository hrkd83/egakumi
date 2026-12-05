"""Create the initial SQL users using a temporary, privately networked ACA Job."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from threading import Event, Lock, Thread
import time
from urllib.parse import urlsplit
from uuid import uuid4

from ..arm_response import DeploymentError
from . import certificate_image, credential_image, sql_foundation
from .credential_image import checked, checked_response
from .private_permissions import check_private_permissions


SQL_API = '2023-08-01'
SQL_DNS_SUFFIX = 'database.windows.net'
JOB_API = '2025-07-01'
DEPLOYMENT_API = '2022-09-01'
IMAGE_REPOSITORY = 'credential-broker'
ATTEMPT_TAG = 'sql-bootstrap-attempt'
TERMINAL = {'Succeeded', 'Failed', 'Stopped', 'Degraded', 'Canceled', 'Cancelled'}


@dataclass(frozen=True)
class Scope:
    group: str
    server: str
    job: str
    environment: str
    deployment: str

    @classmethod
    def from_config(cls, config):
        stem = config['resourceStem']
        group = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['svc']}"
        return cls(group, f'{group}/providers/Microsoft.Sql/servers/sql-{stem}',
                   f'{group}/providers/Microsoft.App/jobs/caj-{stem}-sql-init',
                   f'{group}/providers/Microsoft.App/managedEnvironments/cae-{stem}-broker',
                   f'{group}/providers/Microsoft.Resources/deployments/{stem}-sql-bootstrap')

    @property
    def admin_path(self):
        return self.server + '/administrators/ActiveDirectory?api-version=' + SQL_API

    @property
    def job_path(self):
        return self.job + '?api-version=' + JOB_API

    @property
    def record_path(self):
        return self.deployment + '?api-version=' + DEPLOYMENT_API

    def lease_path(self, config):
        storage = 'st' + config['resourceStem'].replace('-', '') + 'cert'
        return (f'{self.group}/providers/Microsoft.Storage/storageAccounts/{storage}'
                '/blobServices/default/containers/certificate-jobs/lease?api-version=2025-01-01')


@contextmanager
def _lease(config, scope, transport):
    # The ARM container lease serializes attempts from different checkouts. It only
    # protects container deletion at Storage, so existing certificate blobs keep working.
    path, lease_id = scope.lease_path(config), str(uuid4())
    start = time.monotonic()
    acquired = checked_response(transport.request('POST', path,
        {'action': 'Acquire', 'leaseDuration': 60, 'proposedLeaseId': lease_id}, timeout=20),
        allowed=(200,), label='Acquire SQL bootstrap lease')
    if not _same(acquired.get('leaseId'), lease_id):
        raise ValueError('Azure returned an unexpected SQL bootstrap lease identifier')
    expires = start + 55
    stop, lost = Event(), Event()
    lock = Lock()

    def renew():
        nonlocal expires
        with lock:
            now = time.monotonic()
            if lost.is_set() or now >= expires:
                raise ValueError('The SQL bootstrap lease was lost; recover from the Azure record')
            result = checked_response(transport.request('POST', path, {'action': 'Renew', 'leaseId': lease_id}, timeout=20),
                                      allowed=(200,), label='Renew SQL bootstrap lease')
            if not _same(result.get('leaseId'), lease_id):
                raise ValueError('Azure returned an unexpected SQL bootstrap lease identifier')
            expires = now + 55

    def maintain():
        while not stop.wait(15):
            try:
                renew()
            except Exception:
                lost.set()
                return

    class LeasedTransport:
        def request(self, method, *args, **kwargs):
            if lost.is_set() or time.monotonic() >= expires:
                raise ValueError('The SQL bootstrap lease was lost; recover from the Azure record')
            if method == 'GET':
                return transport.request(method, *args, **kwargs, timeout=20)
            renew()
            timeout = min(40, expires - time.monotonic() - 5)
            if timeout <= 0:
                raise ValueError('The SQL bootstrap lease does not have time for the pending Azure request')
            return transport.request(method, *args, **kwargs, timeout=timeout)

    renewal = Thread(target=maintain, daemon=True)
    renewal.start()
    try:
        yield LeasedTransport()
    finally:
        stop.set()
        renewal.join(timeout=5)
        if not lost.is_set() and not renewal.is_alive():
            try:
                checked(transport, 'POST', path, {'action': 'Release', 'leaseId': lease_id},
                        allowed=(200,), label='Release SQL bootstrap lease')
            except Exception:
                # A finite lease expires on its own when a release reply is lost.
                pass


def _same(left, right):
    return isinstance(left, str) and isinstance(right, str) and left.casefold() == right.casefold()


def _get(transport, identifier, api, *, missing=False, label, query=''):
    body = checked(transport, 'GET', identifier + '?api-version=' + api + query,
                   allowed=(200, 404) if missing else (200,), label=label)
    if body and not _same(body.get('id'), identifier):
        raise ValueError(label + ' returned a different resource')
    return body


def _wait(read, predicate, failure, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = read()
        if predicate(body):
            return body
        time.sleep(5)
    raise ValueError(failure)


def _administrator(config, scope, transport):
    server = _get(transport, scope.server, SQL_API, label='Read private SQL server',
                  query='&$expand=administrators/activedirectory')
    p = server.get('properties', {})
    admin = p.get('administrators') or {}
    if (p.get('fullyQualifiedDomainName') != f"sql-{config['resourceStem']}.{SQL_DNS_SUFFIX}"
            or p.get('publicNetworkAccess') != 'Disabled' or admin.get('azureADOnlyAuthentication') is not True
            or not _same(admin.get('tenantId'), config['tenantId']) or not sql_foundation._guid(admin.get('sid'))):
        raise ValueError('The selected SQL server must use private, Entra-only authentication')
    return admin


def _dba(config):
    return config['sqlAdministration']['entraDbaGroupId']


def _is_dba(config, admin):
    return _same(admin.get('sid'), _dba(config)) and admin.get('principalType') == 'Group'


def _replace_admin(config, scope, transport, current, target, name, group=False):
    def submit():
        observed = _administrator(config, scope, transport).get('sid')
        if not any(_same(observed, allowed) for allowed in ((current, target) if group else (current,))):
            raise ValueError('The SQL administrator changed outside the bootstrap attempt')
        try:
            return transport.request('PUT', scope.admin_path, {'properties': {
                'administratorType': 'ActiveDirectory', 'tenantId': config['tenantId'], 'sid': target, 'login': name}})
        except DeploymentError:
            if group:
                # A DBA group read can still show the old value while the prior grant is pending.
                # Only an acknowledged restore can fence that grant before we close the record.
                raise ValueError('Azure SQL did not acknowledge DBA group restoration; recover from the Azure record') from None
            # Observe a possibly accepted grant without sending a second update.
            return None

    # Recovery must fence a possibly accepted switch even if an early GET still shows the group.
    response = (_wait(submit, lambda result: result.get('statusCode') != 409,
                      'Azure SQL still has a conflicting administrator update', 180) if group else submit())
    if response is None:
        return _wait(lambda: _administrator(config, scope, transport),
                     lambda admin: _same(admin.get('sid'), target),
                     'Azure SQL did not confirm the administrator after the response was lost', 180)
    checked_response(response, allowed=(200, 201, 202), label='Set the exact SQL Entra administrator')
    if response['statusCode'] == 202:
        headers = {name.casefold(): value for name, value in response.get('headers', {}).items()}
        link = headers.get('azure-asyncoperation') or headers.get('location') or ''
        parsed = urlsplit(link)
        prefix = '/subscriptions/' + config['subscriptionId'] + '/'
        if (parsed.scheme != 'https' or parsed.netloc.lower() != 'management.azure.com' or parsed.fragment
                or not parsed.path.casefold().startswith(prefix.casefold())
                or '/providers/microsoft.sql/' not in parsed.path.casefold()):
            raise ValueError('Azure SQL returned an unexpected administrator operation link')

        def operation_finished(result):
            body = checked_response(result, allowed=(200, 201, 202, 204), label='Read SQL administrator update')
            status = (body.get('status') or body.get('properties', {}).get('provisioningState') or '').casefold()
            if status in ('failed', 'canceled', 'cancelled'):
                raise ValueError('Azure SQL did not complete the administrator update')
            return result['statusCode'] != 202 and status not in ('accepted', 'running', 'inprogress')

        _wait(lambda: transport.request('GET', link), operation_finished,
              'Azure SQL administrator update is still pending', 180)
    return _wait(lambda: _administrator(config, scope, transport),
                 lambda admin: _same(admin.get('sid'), target) and (not group or _is_dba(config, admin)),
                 'SQL Entra administrator change has not been verified', 180)


def _read_receipt(config, scope, transport):
    deployment = _wait(
        lambda: _get(transport, scope.deployment, DEPLOYMENT_API, missing=True,
                     label='Read SQL bootstrap deployment record'),
        lambda item: item.get('properties', {}).get('provisioningState')
        not in ('Accepted', 'Running', 'Creating', 'Updating'), 'The SQL bootstrap record is still updating', 90)
    if not deployment:
        return None
    props = deployment.get('properties', {})
    record = (props.get('outputs') or {}).get('sqlBootstrap', {}).get('value')
    if (props.get('provisioningState') != 'Succeeded' or not isinstance(record, dict)
            or record.get('version') != 1 or record.get('phase') not in ('pending', 'executed', 'complete', 'recovered')
            or record.get('server') != scope.server or not _same(record.get('dba'), _dba(config))
            or not _same(record.get('tenant'), config['tenantId'])
            or not re.fullmatch(r'[a-f0-9]{32}', str(record.get('attempt')))
            or type(record.get('deadline')) is not int
            or (record.get('principal') is not None and not sql_foundation._guid(record['principal']))):
        raise ValueError('The SQL bootstrap deployment record could not be verified')
    return record


def _save_receipt(config, scope, transport, record, checkpoint):
    # ARM stores only ownership, generation and phase here. No access token or SQL output.
    checked(transport, 'PUT', scope.record_path, {'properties': {'mode': 'Incremental', 'template': {
        '$schema': 'https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#',
        'contentVersion': '1.0.0.0', 'resources': [],
        'outputs': {'sqlBootstrap': {'type': 'object', 'value': record}}}}}, label='Save Azure SQL bootstrap record')

    def read_saved():
        body = _get(transport, scope.deployment, DEPLOYMENT_API, missing=True, label='Verify SQL bootstrap record')
        p = body.get('properties', {})
        if p.get('provisioningState') in ('Failed', 'Canceled'):
            raise ValueError('The SQL bootstrap deployment record could not be saved')
        return p

    _wait(read_saved, lambda p: p.get('provisioningState') == 'Succeeded'
          and (p.get('outputs') or {}).get('sqlBootstrap', {}).get('value') == record,
          'Azure did not confirm the SQL bootstrap record', 90)
    checkpoint(record)


def _owned_job(config, scope, transport, record):
    job = _get(transport, scope.job, JOB_API, missing=True, label='Read SQL bootstrap job')
    if not job:
        return job
    identity = job.get('identity') or {}
    p = job.get('properties') or {}
    tags = job.get('tags') or {}
    if (not _same(p.get('environmentId'), scope.environment)
            or tags.get(ATTEMPT_TAG) != record['attempt'] or tags.get('product') != config['productName']
            or tags.get('environment') != config['environmentName']
            or (record.get('principal') and not _same(identity.get('principalId'), record['principal']))):
        raise ValueError('The temporary SQL job does not belong to the recorded attempt')
    return job


def _executions(scope, transport):
    result = checked(transport, 'GET', scope.job + '/executions?api-version=' + JOB_API,
                     label='List SQL bootstrap executions')
    values = result.get('value')
    if not isinstance(values, list) or len(values) > 1 or result.get('nextLink'):
        raise ValueError('Unexpected SQL bootstrap execution inventory')
    for item in values:
        name = item.get('name')
        if (not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9-]+', name)
                or ('id' in item and not _same(item['id'], scope.job + '/executions/' + name))):
            raise ValueError('The SQL execution belongs to another job')
    return values


def _job_status(scope, transport):
    rows = _executions(scope, transport)
    return rows[0].get('properties', {}).get('status') if rows else None


def _cleanup(config, scope, transport, record, checkpoint):
    job = None
    try:
        job = _owned_job(config, scope, transport, record)
        if not job and record.get('jobCreationPending') and time.time() < record['deadline']:
            # A lost create response can briefly look like absence. Keep the
            # receipt until Azure finds the job or the bounded creation window expires.
            job = _wait(lambda: _owned_job(config, scope, transport, record), bool,
                        'The submitted SQL job creation is unconfirmed; recover after the creation window', 60)
        if job:
            for execution in _executions(scope, transport):
                if execution.get('properties', {}).get('status') not in TERMINAL:
                    checked(transport, 'POST', f"{scope.job}/executions/{execution['name']}/stop?api-version={JOB_API}",
                            allowed=(200, 202, 204, 404, 409), label='Stop the temporary SQL execution')
            _wait(lambda: _job_status(scope, transport), lambda status: status is None or status in TERMINAL,
                  'The temporary SQL execution is still stopping', 90)
    finally:
        # Restore the database authority even if the worker stop request failed.
        admin = _administrator(config, scope, transport)
        if not _is_dba(config, admin) and not _same(admin.get('sid'), record.get('principal')):
            raise ValueError('Refusing to replace an unexpected SQL Entra administrator')
        if record.get('principal') is not None:
            _replace_admin(config, scope, transport, record['principal'], _dba(config),
                           config['sqlAdministration']['entraDbaGroupName'], group=True)
        if job:
            _owned_job(config, scope, transport, record)
            checked(transport, 'DELETE', scope.job_path, allowed=(200, 202, 204, 404), label='Delete the temporary SQL job')
            # Azure may clear the system identity before the deleting Job returns 404.
            # After authorizing DELETE we only read its exact resource ID until it is gone.
            _wait(lambda: _get(transport, scope.job, JOB_API, missing=True, label='Verify SQL bootstrap job deletion'),
                  lambda item: not item,
                  'The temporary SQL job and its system-assigned identity have not been removed', 180)
    complete = {**record, 'phase': 'complete' if record['phase'] == 'executed' else 'recovered',
                'dbaRestored': True, 'jobAndIdentityRemoved': True, 'jobCreationPending': False}
    _save_receipt(config, scope, transport, complete, checkpoint)
    return complete


def recover(config, transport, workspace, save_json, *, interrupt=False):
    """Recover an interrupted run from Azure state, even from a different checkout."""
    scope = Scope.from_config(config)
    record = _read_receipt(config, scope, transport)
    if record is None or record['phase'] in ('complete', 'recovered'):
        return record
    with _lease(config, scope, transport) as selected:
        return _recover_owned(config, scope, selected, _write_local(workspace, save_json), interrupt=interrupt)


def _recover_owned(config, scope, transport, checkpoint, *, interrupt=False):
    record = _read_receipt(config, scope, transport)
    if record is None or record['phase'] in ('complete', 'recovered'):
        return record
    if not interrupt and time.time() < record['deadline']:
        raise ValueError('A SQL bootstrap attempt may still be active; use recover-sql-bootstrap to recover it')
    return _cleanup(config, scope, transport, record, checkpoint)


def _targets(config, scope, outputs, transport):
    stem = config['resourceStem']
    foundation, portal = outputs['gatewayFoundation'], outputs['portal']
    identities, generations = {}, {}
    for alias, output, server_key, purpose in (
            ('credentials', foundation, 'sqlServer', 'credential-schema'), ('portal', portal, 'sharedSqlServer', 'portal-schema')):
        server, _, database_id = sql_foundation.database_binding(config, output, alias, server_key=server_key)
        if server != scope.server:
            raise ValueError('The selected database is not part of the intended SQL server')
        database = _get(transport, database_id, SQL_API, label='Read SQL bootstrap database').get('properties', {})
        if database.get('status') != 'Online' or not sql_foundation._guid(database.get('databaseId')):
            raise ValueError('The SQL database must be online with a verified generation')
        identity = sql_foundation.identity_binding(config, output.get('schemaIdentity'), purpose)
        sql_foundation.verify_identity(config, identity, transport, checked)
        identities[alias] = identity['clientId']
        generations[alias] = database['databaseId']

    environment = _get(transport, scope.environment, JOB_API, label='Read internal Broker environment')
    vnet = environment.get('properties', {}).get('vnetConfiguration') or {}
    if (not _same(foundation.get('brokerEnvironmentId'), scope.environment) or vnet.get('internal') is not True
            or not _same(vnet.get('infrastructureSubnetId'), foundation.get('brokerSubnetId'))
            or environment.get('properties', {}).get('publicNetworkAccess') != 'Disabled'):
        raise ValueError('The SQL job requires the owned internal Broker environment')

    registry = 'acr' + stem.replace('-', '')
    pull = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['id']}"
            f"/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-{stem}-cert-pull")
    if foundation.get('registryName') != registry:
        raise ValueError('The SQL job requires the owned private registry and pull identity')
    pull_properties = _get(transport, pull, '2023-01-31', label='Read registry-only pull identity').get('properties', {})
    principal = pull_properties.get('principalId')
    if not _same(pull_properties.get('tenantId'), config['tenantId']) or not sql_foundation._guid(principal):
        raise ValueError('The SQL job registry pull identity differs from its configured tenant')
    return identities, generations, registry, pull


def _build(config, outputs, transport, workspace, save_json):
    state = {'outputs': {**outputs, 'credentialBroker': {'registryName': outputs['gatewayFoundation']['registryName']}}}
    targets = credential_image.build_targets(config, state)
    path = workspace.checked(workspace.state / 'credential-broker-build.json')
    if path.exists():
        check_private_permissions(path)
    prior = credential_image.read_build_receipt(path)

    def record(value):
        save_json(path, value)

    if prior and prior.get('temporaryResourcesRemoved') is not True:
        prior = certificate_image._reconcile_build(config, targets, prior, transport, record,
                                                   parser=credential_image.parse_build_result)
    source, fingerprint = credential_image.source_bundle()
    digest = credential_image.reusable_image(config, state, fingerprint, path, transport=transport)
    if digest:
        return digest
    return credential_image.build_image(config, state, transport, data=source, source_hash=fingerprint,
                                        record=record, prior_receipt=prior, registry_api=certificate_image.REGISTRY_API, pipeline=(
        credential_image.build_targets, credential_image.render_build_script, credential_image.parse_build_result,
        certificate_image.ensure_private_registry, 'SQL 初期化'))


def _job_body(config, scope, record, identities, registry, pull, digest):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError('SQL bootstrap requires an immutable image digest')
    server = registry + '.azurecr.io'
    values = {
        'SQL_BOOTSTRAP_RESOURCE_STEM': config['resourceStem'],
        'SQL_BOOTSTRAP_SERVER': '.'.join((scope.server.rsplit('/', 1)[-1], SQL_DNS_SUFFIX)),
        'SQL_BOOTSTRAP_CREDENTIAL_SCHEMA_CLIENT_ID': identities['credentials'],
        'SQL_BOOTSTRAP_PORTAL_SCHEMA_CLIENT_ID': identities['portal'],
    }
    return {'location': config['location'], 'tags': {**config['tags'], ATTEMPT_TAG: record['attempt']},
            'identity': {'type': 'SystemAssigned, UserAssigned', 'userAssignedIdentities': {pull: {}}},
            'properties': {
                'environmentId': scope.environment, 'workloadProfileName': 'Consumption',
                'configuration': {'triggerType': 'Manual', 'replicaRetryLimit': 0, 'replicaTimeout': 300,
                                  'manualTriggerConfig': {'parallelism': 1, 'replicaCompletionCount': 1},
                                  'registries': [{'server': server, 'identity': pull}],
                                  'identitySettings': [{'identity': pull, 'lifecycle': 'None'},
                                                       {'identity': 'system', 'lifecycle': 'Main'}]},
                'template': {'containers': [{'name': 'sql-bootstrap',
                                              'image': f'{server}/{IMAGE_REPOSITORY}@{digest}',
                                              'command': ['python', '-B', '-m', 'credential_broker.bootstrap_sql'],
                                              'env': [{'name': key, 'value': value} for key, value in values.items()],
                                              'resources': {'cpu': 0.5, 'memory': '1Gi'}}]}}}


def _ready_job(job, config):
    if (job.get('properties') or {}).get('provisioningState') in ('Failed', 'Canceled'):
        raise ValueError('The temporary SQL job could not be provisioned')
    identity = job.get('identity') or {}
    return ((job.get('properties') or {}).get('provisioningState') == 'Succeeded'
            and sql_foundation._guid(identity.get('principalId')) and _same(identity.get('tenantId'), config['tenantId']))


def _verify_job_template(job, requested):
    actual = job['properties']
    expected = requested['properties']
    identity = job['identity']
    observed_pull = {item.casefold() for item in (identity.get('userAssignedIdentities') or {})}
    expected_pull = {item.casefold() for item in requested['identity']['userAssignedIdentities']}
    if observed_pull != expected_pull:
        raise ValueError('The temporary SQL job pull identity differs from the requested job')
    if any(actual['configuration'].get(field) != expected['configuration'][field]
           for field in ('triggerType', 'replicaRetryLimit', 'replicaTimeout')):
        raise ValueError('The temporary SQL job execution limit differs from the requested job')
    observed_settings = actual['configuration'].get('identitySettings') or []
    expected_settings = expected['configuration']['identitySettings']
    if (len(observed_settings) != len(expected_settings)
            or {(item['identity'].casefold(), item['lifecycle']) for item in observed_settings}
            != {(item['identity'].casefold(), item['lifecycle']) for item in expected_settings}):
        raise ValueError('The temporary SQL job identity lifecycle differs from the requested job')
    containers = actual['template'].get('containers') or []
    expected_container = expected['template']['containers'][0]
    if (len(containers) != 1 or actual['template'].get('initContainers') or actual['template'].get('volumes')
            or any(containers[0].get(field) != expected_container[field] for field in ('name', 'image', 'command', 'env'))
            or containers[0].get('args') or containers[0].get('volumeMounts')):
        raise ValueError('The temporary SQL job template differs from the requested SQL worker')


def _write_local(workspace, save_json):
    path = workspace.checked(workspace.state / 'sql-bootstrap.json')
    return lambda record: save_json(path, {**record, 'observedAtUtc': datetime.now(timezone.utc).isoformat()})


def complete(config, outputs, transport, workspace, save_json):
    """This stage runs under the existing deployment lock, before azd reports success."""
    scope = Scope.from_config(config)
    checkpoint = _write_local(workspace, save_json)
    with _lease(config, scope, transport) as selected:
        return _complete_owned(config, scope, outputs, selected, workspace, save_json, checkpoint, transport)


def _complete_owned(config, scope, outputs, transport, workspace, save_json, checkpoint, build_transport):
    prior = _recover_owned(config, scope, transport, checkpoint)
    if not _is_dba(config, _administrator(config, scope, transport)):
        raise ValueError('The configured DBA group must be the SQL Entra administrator before bootstrap')
    identities, generations, registry, pull = _targets(config, scope, outputs, transport)
    if prior and prior['phase'] == 'complete' and prior.get('databases') == generations:
        if prior.get('schemaIdentities') != identities:
            raise ValueError('The SQL schema identities changed after bootstrap')
        if _get(transport, scope.job, JOB_API, missing=True, label='Check for a remaining SQL bootstrap job'):
            raise ValueError('A SQL bootstrap job still exists after completion')
        checkpoint(prior)
        return prior
    if _get(transport, scope.job, JOB_API, missing=True, label='Check for a conflicting SQL bootstrap job'):
        raise ValueError('A SQL bootstrap job already exists without a matching recovery record')

    # Image-build resources have their own exact cleanup and must still be
    # recoverable if the later SQL operation's lease is lost.
    digest = _build(config, outputs, build_transport, workspace, save_json)
    record = {'version': 1, 'phase': 'pending', 'tenant': config['tenantId'], 'server': scope.server,
              'dba': _dba(config), 'attempt': uuid4().hex, 'deadline': int(time.time()) + 1800,
              'principal': None, 'databases': generations, 'schemaIdentities': identities, 'jobCreationPending': True}
    requested = _job_body(config, scope, record, identities, registry, pull, digest)
    _save_receipt(config, scope, transport, record, checkpoint)
    try:
        response = transport.request('PUT', scope.job_path, requested)
        if response.get('statusCode') in (400, 401, 403, 404):
            record = {**record, 'jobCreationPending': False}
        checked_response(response, label='Create temporary private SQL job')
        job = _wait(lambda: _owned_job(config, scope, transport, record), lambda job: _ready_job(job, config),
                    'The SQL bootstrap job identity was not ready', 240)
        _verify_job_template(job, requested)
        record = {**record, 'principal': job['identity']['principalId'], 'jobCreationPending': False}
        _save_receipt(config, scope, transport, record, checkpoint)
        _replace_admin(config, scope, transport, _dba(config), record['principal'], scope.job.rsplit('/', 1)[-1])
        checked(transport, 'POST', scope.job + '/start?api-version=' + JOB_API, label='Start the SQL bootstrap job')
        status = _wait(lambda: _job_status(scope, transport), lambda value: value in TERMINAL,
                       'The SQL bootstrap job did not finish in time', 400)
        if status != 'Succeeded':
            raise ValueError('The SQL bootstrap job failed; consult the private Broker environment logs')
        record = {**record, 'phase': 'executed'}
        _save_receipt(config, scope, transport, record, checkpoint)
    finally:
        result = _cleanup(config, scope, transport, record, checkpoint)
    return result
