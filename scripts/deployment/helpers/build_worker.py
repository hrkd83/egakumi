"""イメージ作成と証明書照合に専用の期限付きLinux VMを用意する。"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from ..arm_response import DeploymentError, require_success, same_azure_location
from .configuration import load_ssh_public_key
from .paths import REPOSITORY, local_paths, private_parent
from .private_permissions import protect_new_path
from .registry_naming import registry_name
from .subnet_names import subnet_resource_id
from .tags import resource_tags


BUILD_WORKER_SIZE = 'Standard_D2as_v6'
BUILD_WORKER_IMAGE = {'publisher': 'Canonical', 'offer': 'ubuntu-24_04-lts',
                      'sku': 'server', 'version': '24.04.202610160'}
COMPUTE_API = '2024-07-01'
NETWORK_API = '2024-05-01'
DISK_API = '2024-03-02'
IDENTITY_API = '2023-01-31'
ROLE_API = '2022-04-01'
ACR_WRITER = '2a1e307c-b015-4ebd-883e-5b7698a07328'
BLOB_READER = '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
RECEIPT = 'certificate-receipt'
PURPOSES = {'certificate-jobs', 'credential-broker', 'portal', 'gateway-audit-relay', 'gateway-audit-index', 'pii-relay', RECEIPT}
ATTEMPT = re.compile(r'[a-f0-9]{32}')
TERMINAL = {'Succeeded', 'Failed', 'TimedOut', 'Canceled'}
ACL_REPOSITORY = '@Request[Microsoft.ContainerRegistry/registries/repositories:name]'
IMDS_ORIGIN = 'http://169.254.169.254'
STORAGE_AUDIENCE = 'https://storage.azure.com/'


def _same(left, right):
    return isinstance(left, str) and isinstance(right, str) and left.casefold() == right.casefold()


def _guid(value):
    try:
        return UUID(value).int != 0 and _same(str(UUID(value)), value)
    except (TypeError, ValueError, AttributeError):
        return False


def _checked(transport, method, path, *, label, body=None, allowed=(200, 201, 202, 204)):
    return require_success(transport.request(method, path, body), label, allowed=allowed)


def _read(transport, resource, api):
    response = transport.request('GET', resource + '?api-version=' + api)
    if response.get('statusCode') == 404:
        return {}
    body = require_success(response, 'Read selected build worker resource', allowed=(200,))
    if body and not _same(body.get('id'), resource):
        raise ValueError('Build worker resource readback belongs to another resource')
    return body


def _group(config, role):
    return f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames'][role]}"


def _worker_prefix(config, kind):
    return f"{config['resourceStem']}-{kind}-"


def _format_time(value):
    return value.strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_time(value):
    try:
        parsed = datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        if value == _format_time(parsed):
            return parsed
    except (TypeError, ValueError):
        pass
    raise ValueError('The build worker expiry could not be verified')


@dataclass(frozen=True)
class Worker:
    config: dict
    purpose: str
    attempt: str
    expiry: datetime
    blob_attempt: str = ''

    def __post_init__(self):
        if (self.purpose not in PURPOSES or not ATTEMPT.fullmatch(self.attempt)
                or (self.purpose == RECEIPT and not ATTEMPT.fullmatch(self.blob_attempt))
                or (self.purpose != RECEIPT and self.blob_attempt)):
            raise ValueError('The selected build worker purpose or operation is invalid')

    @property
    def name(self):
        kind = 'receipt' if self.purpose == RECEIPT else 'build'
        return 'vm-' + _worker_prefix(self.config, kind) + self.attempt[:16]

    @property
    def vm_id(self):
        return _group(self.config, 'maint') + '/providers/Microsoft.Compute/virtualMachines/' + self.name

    @property
    def nic_id(self):
        return (_group(self.config, 'maint') + '/providers/Microsoft.Network/networkInterfaces/nic-'
                + self.name.removeprefix('vm-'))

    @property
    def disk_id(self):
        return _group(self.config, 'maint') + '/providers/Microsoft.Compute/disks/' + self.name + '-os'

    @property
    def identity_id(self):
        return (_group(self.config, 'id') + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/'
                + 'id-' + self.name.removeprefix('vm-'))

    @property
    def command_id(self):
        return self.vm_id + '/runCommands/work'

    @property
    def tags(self):
        return {**resource_tags(self.config, 'maint', deployment='script'),
                'egakumi-worker': self.purpose, 'egakumi-worker-attempt': self.attempt,
                'egakumi-worker-expiry': _format_time(self.expiry), 'egakumi-worker-blob-attempt': self.blob_attempt or 'none'}

    @property
    def identity_tags(self):
        return {**self.tags, 'module': 'id'}

    @property
    def scope(self):
        if self.purpose == RECEIPT:
            stem = self.config['resourceStem'].replace('-', '')
            return _group(self.config, 'svc') + f'/providers/Microsoft.Storage/storageAccounts/st{stem}cert/blobServices/default/containers/certificate-jobs'
        return _group(self.config, 'svc') + '/providers/Microsoft.ContainerRegistry/registries/' + registry_name(self.config['resourceStem'])

    @property
    def role_id(self):
        name = str(uuid5(NAMESPACE_URL, self.vm_id.casefold() + '/temporary-data-role/' + self.attempt))
        return self.scope + '/providers/Microsoft.Authorization/roleAssignments/' + name

    def assignment(self, principal):
        definition = BLOB_READER if self.purpose == RECEIPT else ACR_WRITER
        if self.purpose == RECEIPT:
            expires = self.expiry.strftime('%Y-%m-%dT%H:%M:%S.0000000Z')
            condition = ('(ActionMatches{\'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read\'} '
                         'AND !(SubOperationMatches{\'Blob.List\'}) '
                         'AND @Resource[Microsoft.Storage/storageAccounts/blobServices/containers/blobs:path] '
                         f"StringEquals 'receipts/{self.blob_attempt}.json' "
                         f"AND @Environment[UtcNow] DateTimeLessThan '{expires}')")
        else:
            protected = ' AND '.join(f"!(ActionMatches{{'Microsoft.ContainerRegistry/registries/repositories/{action}'}})"
                                     for action in ('content/read', 'metadata/read', 'content/write', 'metadata/write'))
            condition = f"(({protected}) OR ({ACL_REPOSITORY} StringEqualsIgnoreCase '{self.purpose}'))"
        return {'principalId': principal, 'principalType': 'ServicePrincipal', 'conditionVersion': '2.0',
                'condition': condition, 'description': 'egakumi temporary Linux worker ' + self.attempt,
                'roleDefinitionId': '/subscriptions/' + self.config['subscriptionId']
                + '/providers/Microsoft.Authorization/roleDefinitions/' + definition}

    def receipt(self):
        return {'workerAttempt': self.attempt, 'workerPurpose': self.purpose, 'workerExpiry': _format_time(self.expiry),
                'workerBlobAttempt': self.blob_attempt, 'workerId': self.vm_id,
                'workerIdentityId': self.identity_id, 'temporaryRoleId': self.role_id,
                'commandId': self.command_id}


def _owns(worker, body, *, identity=False):
    tags = body.get('tags') or {}
    expected = worker.identity_tags if identity else worker.tags
    required = ('azd-product', 'azd-env-name', 'module', 'deployment', 'egakumi-worker', 'egakumi-worker-attempt',
                'egakumi-worker-expiry', 'egakumi-worker-blob-attempt')
    if any(tags.get(key) != expected[key] for key in required):
        raise ValueError('The build worker ownership tags do not match the selected attempt')


def _validate_nic(worker, nic):
    _owns(worker, nic)
    items = (nic.get('properties') or {}).get('ipConfigurations') or []
    if len(items) != 1:
        raise ValueError('The build worker NIC does not match the isolated subnet')
    props = items[0].get('properties') or {}
    if props.get('publicIPAddress') or not _same((props.get('subnet') or {}).get('id'), subnet_resource_id(worker.config, 'build')):
        raise ValueError('The build worker NIC does not match the isolated subnet')


def _validate_vm(worker, vm, *, cleanup=False):
    _owns(worker, vm)
    props = vm.get('properties') or {}
    disk = (props.get('storageProfile') or {}).get('osDisk') or {}
    nics = (props.get('networkProfile') or {}).get('networkInterfaces') or []
    disk_id = (disk.get('managedDisk') or {}).get('id')
    identity = vm.get('identity') or {}
    identity_type = identity.get('type')
    user_identities = identity.get('userAssignedIdentities') or {}
    assignments = ([item for identifier, item in user_identities.items() if _same(identifier, worker.identity_id)]
                   if isinstance(user_identities, dict) else [])
    # Deleting the owned VM detaches any additional identities without deleting them.
    dedicated_only = (identity_type == 'UserAssigned' and not identity.get('principalId') and isinstance(user_identities, dict)
                      and len(user_identities) == 1)
    user_identity_attached = identity_type in ('UserAssigned', 'SystemAssigned, UserAssigned', 'UserAssigned, SystemAssigned')
    if (len(nics) != 1 or not _same(nics[0].get('id'), worker.nic_id)
            or (disk_id is None and disk.get('name') != worker.name + '-os')
            or (disk_id is not None and not _same(disk_id, worker.disk_id))
            or disk.get('osType') != 'Linux' or disk.get('deleteOption') != 'Delete'
            or (props.get('storageProfile') or {}).get('dataDisks')
            or len(assignments) != 1 or not isinstance(assignments[0], dict)
            or not (dedicated_only or cleanup and user_identity_attached)):
        raise ValueError('The temporary Linux VM has unexpected disks, interfaces, or identity')
    return assignments[0]


def _validate_identity(worker, identity):
    _owns(worker, identity, identity=True)
    properties = identity.get('properties') or {}
    if (not _same(identity.get('id'), worker.identity_id)
            or not _same(identity.get('type'), 'Microsoft.ManagedIdentity/userAssignedIdentities')
            or not same_azure_location(identity.get('location'), worker.config['location'])
            or not _same(properties.get('tenantId'), worker.config['tenantId'])
            or not all(_guid(properties.get(key)) for key in ('principalId', 'clientId'))):
        raise ValueError('The dedicated build worker identity could not be verified')
    return properties


def _worker_principal(worker, vm, identity):
    attached = _validate_vm(worker, vm)
    properties = _validate_identity(worker, identity)
    if not all(_same(attached.get(key), properties[key]) for key in ('principalId', 'clientId')):
        raise ValueError('The build worker VM attachment differs from its dedicated identity')
    return properties['principalId']


def _validate_disk(worker, disk):
    _owns(worker, disk)
    if ((disk.get('properties') or {}).get('osType') != 'Linux'
            or disk.get('managedByExtended')
            or disk.get('managedBy') and not _same(disk['managedBy'], worker.vm_id)):
        raise ValueError('The temporary OS disk does not belong to the verified Linux VM')


def _key(config):
    """Azure VM最初の入力用の公開鍵だけを返し、秘密鍵は配備前に破棄する。"""
    executable = shutil.which('ssh-keygen')
    if not executable:
        raise ValueError('Install OpenSSH ssh-keygen on the deployment workstation')
    workspace = local_paths(config, REPOSITORY)
    parent = private_parent(workspace.parameters, workspace.repository).parent
    with tempfile.TemporaryDirectory(prefix='.worker-key-', dir=parent) as folder:
        protect_new_path(Path(folder), directory=True)
        key = Path(folder) / 'key'
        result = subprocess.run([executable, '-q', '-t', 'rsa', '-b', '3072', '-N', '', '-C', 'discard', '-f', str(key)],
                                stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=45)
        if result.returncode:
            raise ValueError('Could not prepare the ephemeral Linux VM public key')
        return load_ssh_public_key(str(key.with_suffix('.pub')))


def _cloud_init(worker):
    expiry = worker.expiry.strftime('%Y-%m-%d %H:%M:%S UTC')
    return base64.b64encode(f'''#cloud-config
ssh_pwauth: false
disable_root: true
write_files:
  - path: /etc/systemd/system/egakumi-worker-expiry.service
    content: |
      [Service]
      Type=oneshot
      ExecStart=/usr/bin/systemctl poweroff
  - path: /etc/systemd/system/egakumi-worker-expiry.timer
    content: |
      [Timer]
      OnCalendar={expiry}
      AccuracySec=1s
      Persistent=true
      [Install]
      WantedBy=timers.target
runcmd:
  - [systemctl, daemon-reload]
  - [systemctl, enable, --now, egakumi-worker-expiry.timer]
  - [systemctl, mask, --now, ssh.socket, ssh.service]
  - [passwd, -l, svcbuild]
'''.encode()).decode()


def _vm(worker, public_key):
    return {'location': worker.config['location'], 'tags': worker.tags,
            'identity': {'type': 'UserAssigned', 'userAssignedIdentities': {worker.identity_id: {}}},
            'properties': {'hardwareProfile': {'vmSize': BUILD_WORKER_SIZE},
                'securityProfile': {'securityType': 'TrustedLaunch', 'encryptionAtHost': True,
                    'uefiSettings': {'secureBootEnabled': True, 'vTpmEnabled': True}},
                'osProfile': {'computerName': worker.name, 'adminUsername': 'svcbuild', 'customData': _cloud_init(worker),
                    'linuxConfiguration': {'disablePasswordAuthentication': True, 'provisionVMAgent': True,
                        'ssh': {'publicKeys': [{'path': '/home/svcbuild/.ssh/authorized_keys', 'keyData': public_key}]}}},
                'storageProfile': {'diskControllerType': 'NVMe',
                    'imageReference': BUILD_WORKER_IMAGE,
                    'osDisk': {'name': worker.name + '-os', 'osType': 'Linux',
                               'createOption': 'FromImage', 'deleteOption': 'Delete',
                               'managedDisk': {'storageAccountType': 'StandardSSD_LRS'}}},
                'networkProfile': {'networkInterfaces': [{'id': worker.nic_id, 'properties': {'primary': True,
                                                                                             'deleteOption': 'Delete'}}]}}}


def _wait(transport, resource, api, predicate, *, sleep, timeout=300):
    for _ in range(timeout // 5):
        item = _read(transport, resource, api)
        if predicate(item):
            return item
        if (item.get('properties') or {}).get('provisioningState') in ('Failed', 'Canceled'):
            raise ValueError('Build worker resource provisioning did not complete')
        sleep(5)
    raise ValueError('Build worker resource state could not be confirmed in time')


def _remove(transport, resource, api, *, sleep):
    path = resource + '?api-version=' + api
    _checked(transport, 'DELETE', path, label='Remove temporary build worker resource',
             allowed=(200, 202, 204, 404))
    for _ in range(60):
        response = transport.request('GET', path)
        if response.get('statusCode') == 404:
            return
        require_success(response, 'Verify removal of the temporary build worker resource', allowed=(200, 202))
        sleep(5)
    raise ValueError('Temporary Linux worker removal could not be confirmed')


def _cleanup(worker, transport, *, sleep, report_phase=lambda _: None):
    report_phase('verify-network-interface')
    nic = _read(transport, worker.nic_id, NETWORK_API)
    if nic:
        _validate_nic(worker, nic)
    report_phase('verify-virtual-machine')
    vm = _read(transport, worker.vm_id, COMPUTE_API)
    if vm:
        _validate_vm(worker, vm, cleanup=True)
    report_phase('verify-user-assigned-identity')
    identity = _read(transport, worker.identity_id, IDENTITY_API)
    principal = _validate_identity(worker, identity)['principalId'] if identity else None
    report_phase('verify-role-assignment')
    assignment = _read(transport, worker.role_id, ROLE_API)
    if assignment:
        tagged_principal = (nic.get('tags') or {}).get('egakumi-worker-principal')
        if principal and tagged_principal and not _same(principal, tagged_principal):
            raise ValueError('The build worker role principal differs from its recovery tags')
        principal = principal or tagged_principal
        if not _guid(principal):
            raise ValueError('The orphaned build worker role principal could not be verified')
        _validate_assignment(worker, assignment, principal)
        report_phase('revoke-role-assignment')
        try:
            _remove(transport, worker.role_id, ROLE_API, sleep=sleep)
        except (OSError, RuntimeError, ValueError):
            # Preserve the identity and tags for the next recovery while stopping
            # compute that could still obtain a token when RBAC is unavailable.
            if vm:
                report_phase('deallocate-virtual-machine')
                _checked(transport, 'POST', worker.vm_id + '/deallocate?api-version=' + COMPUTE_API,
                         label='Stop a temporary Linux worker with a pending access revocation', allowed=(200, 202, 204))
                report_phase('revoke-role-assignment')
            raise
    report_phase('remove-virtual-machine')
    if vm:
        _remove(transport, worker.vm_id, COMPUTE_API, sleep=sleep)
    report_phase('remove-network-interface')
    remaining = _read(transport, worker.nic_id, NETWORK_API)
    if remaining:
        _validate_nic(worker, remaining)
        _remove(transport, worker.nic_id, NETWORK_API, sleep=sleep)
    report_phase('remove-os-disk')
    disk = _read(transport, worker.disk_id, DISK_API)
    if disk:
        # Azure automatically deletes the named OS disk. Require known attempt
        # ownership and a detached disk before cleaning an incomplete deletion.
        if (disk.get('tags') or {}).get('egakumi-worker'):
            _validate_disk(worker, disk)
        elif not (nic or vm):
            raise ValueError('The temporary worker OS disk ownership could not be verified')
        if disk.get('managedBy') or (disk.get('properties') or {}).get('diskState') != 'Unattached':
            disk = _wait(transport, worker.disk_id, DISK_API, lambda item: not item or
                         not item.get('managedBy') and (item.get('properties') or {}).get('diskState') == 'Unattached', sleep=sleep)
        if disk:
            _remove(transport, worker.disk_id, DISK_API, sleep=sleep)
    report_phase('remove-user-assigned-identity')
    if identity:
        _remove(transport, worker.identity_id, IDENTITY_API, sleep=sleep)


def _validate_assignment(worker, assignment, principal):
    props = assignment.get('properties') or {}
    expected = worker.assignment(principal)
    if (not _same(props.get('scope'), worker.scope)
            or any(not _same(props.get(key), expected[key]) for key in
                   ('roleDefinitionId', 'principalId', 'principalType', 'description', 'conditionVersion'))
            or re.sub(r'\s+', '', props.get('condition') or '') != re.sub(r'\s+', '', expected['condition'])):
        raise ValueError('The temporary build worker role does not match its recorded scope')


def _ready(worker, transport, *, sleep):
    command = worker.vm_id + '/runCommands/verify-isolation'
    expiry = worker.expiry.strftime('%Y-%m-%d %H:%M:%S UTC')
    script = f'''#!/bin/bash
set -euo pipefail
cloud-init status --wait >/dev/null 2>&1
systemctl is-active --quiet egakumi-worker-expiry.timer
systemctl cat egakumi-worker-expiry.timer | grep -Fxq 'OnCalendar={expiry}'
systemctl cat egakumi-worker-expiry.service | grep -Fxq 'ExecStart=/usr/bin/systemctl poweroff'
test "$(systemctl is-enabled ssh.socket 2>/dev/null)" = masked
test "$(systemctl is-enabled ssh.service 2>/dev/null)" = masked
! systemctl is-active --quiet ssh.socket
! systemctl is-active --quiet ssh.service
test -z "$(ss -Htln 'sport = :22')"
'''
    body = {'location': worker.config['location'], 'tags': worker.tags, 'properties': {
        'source': {'script': script}, 'asyncExecution': True, 'timeoutInSeconds': 300,
        'treatFailureAsDeploymentFailure': True}}
    _checked(transport, 'PUT', command + '?api-version=' + COMPUTE_API, label='Verify temporary Linux worker isolation', body=body)
    for _ in range(60):
        response = transport.request('GET', command + '?api-version=' + COMPUTE_API + '&$expand=instanceView')
        if response.get('statusCode') == 404:
            sleep(5)
            continue
        observed = require_success(response, 'Read temporary Linux worker isolation', allowed=(200,))
        if (not _same(observed.get('id'), command)
                or (observed.get('properties') or {}).get('source') != body['properties']['source']):
            raise ValueError('Worker isolation verification does not match the selected command')
        view = (observed.get('properties') or {}).get('instanceView') or {}
        if view.get('executionState') in TERMINAL:
            if view.get('executionState') != 'Succeeded' or view.get('exitCode') != 0:
                raise ValueError('The temporary Linux worker isolation could not be confirmed')
            return
        sleep(5)
    raise ValueError('The temporary Linux worker isolation did not become ready')


def _grant_role(worker, transport, *, sleep):
    vm = _read(transport, worker.vm_id, COMPUTE_API)
    identity = _read(transport, worker.identity_id, IDENTITY_API)
    principal = _worker_principal(worker, vm, identity)
    nic = _read(transport, worker.nic_id, NETWORK_API)
    _validate_nic(worker, nic)
    if not _same(nic.get('tags', {}).get('egakumi-worker-principal'), principal):
        raise ValueError('The recovery identity of the temporary worker could not be verified')
    _checked(transport, 'PUT', worker.role_id + '?api-version=' + ROLE_API,
             body={'properties': worker.assignment(principal)}, label='Grant the worker its temporary data role')
    assignment = _wait(transport, worker.role_id, ROLE_API, bool, sleep=sleep, timeout=60)
    _validate_assignment(worker, assignment, principal)


def grant_push_role(worker, transport, *, sleep):
    """イメージ作成の完了後、同じ一時VMのIDにだけACR権限を付ける。"""
    if worker.purpose == RECEIPT or datetime.now(timezone.utc) >= worker.expiry:
        raise ValueError('The temporary build worker cannot enter image push')
    _grant_role(worker, transport, sleep=sleep)


def _failure_detail(phase, error):
    detail = {'phase': phase, 'code': 'unexpected-error'}
    if isinstance(error, (KeyboardInterrupt, SystemExit, GeneratorExit)):
        detail['code'] = 'interrupted'
    elif isinstance(error, DeploymentError):
        detail['code'] = 'azure-operation'
        status = re.search(r' \(HTTP ([1-5][0-9]{2})\)\Z', str(error))
        if status:
            detail['httpStatus'] = int(status[1])
    elif isinstance(error, TimeoutError):
        detail['code'] = 'timeout'
    elif isinstance(error, OSError):
        detail['code'] = 'io-error'
    elif isinstance(error, ValueError):
        detail['code'] = 'unverified-worker-state'
    return detail


@contextmanager
def worker_session(config, transport, purpose, *, save, blob_attempt='', sleep=time.sleep, create_key=None):
    """隔離済みのワーカーを用意し、証跡受領のときだけ読取権限を準備する。"""
    worker = Worker(config, purpose, uuid4().hex, datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=80), blob_attempt)
    public_key = (create_key or _key)(config)
    save(worker.receipt())
    operation_phase = 'create-user-assigned-identity'
    operation_failure = None
    try:
        _checked(transport, 'PUT', worker.identity_id + '?api-version=' + IDENTITY_API,
                 body={'location': config['location'], 'tags': worker.identity_tags},
                 label='Create a dedicated identity for the temporary worker')
        identity = _wait(transport, worker.identity_id, IDENTITY_API, bool, sleep=sleep)
        _validate_identity(worker, identity)
        operation_phase = 'create-network-interface'
        nic_body = {'location': config['location'], 'tags': worker.tags,
                    'properties': {'enableAcceleratedNetworking': True,
                        'ipConfigurations': [{'name': 'private', 'properties': {'privateIPAllocationMethod': 'Dynamic',
                        'subnet': {'id': subnet_resource_id(config, 'build')}}}]}}
        nic_path = worker.nic_id + '?api-version=' + NETWORK_API
        _checked(transport, 'PUT', nic_path, body=nic_body, label='Create a private interface for the temporary worker')
        nic = _wait(transport, worker.nic_id, NETWORK_API,
                    lambda item: (item.get('properties') or {}).get('provisioningState') == 'Succeeded', sleep=sleep)
        _validate_nic(worker, nic)
        operation_phase = 'create-virtual-machine'
        _checked(transport, 'PUT', worker.vm_id + '?api-version=' + COMPUTE_API,
                 body=_vm(worker, public_key), label='Create a temporary Linux worker')
        vm = _wait(transport, worker.vm_id, COMPUTE_API,
                   lambda item: (item.get('properties') or {}).get('provisioningState') == 'Succeeded', sleep=sleep, timeout=600)
        principal = _worker_principal(worker, vm, identity)
        operation_phase = 'verify-os-disk'
        disk = _read(transport, worker.disk_id, DISK_API)
        if not _same(disk.get('managedBy'), worker.vm_id):
            raise ValueError('The attached temporary OS disk could not be confirmed')
        disk_path = worker.disk_id + '?api-version=' + DISK_API
        _checked(transport, 'PATCH', disk_path, body={'tags': worker.tags}, label='Record ownership of the temporary OS disk')
        disk = _wait(transport, worker.disk_id, DISK_API,
                     lambda item: (item.get('tags') or {}).get('egakumi-worker-attempt') == worker.attempt,
                     sleep=sleep, timeout=60)
        _validate_disk(worker, disk)
        operation_phase = 'verify-worker-isolation'
        _ready(worker, transport, sleep=sleep)
        operation_phase = 'record-recovery-identity'
        tags = {**worker.tags, 'egakumi-worker-principal': principal}
        _checked(transport, 'PATCH', nic_path, body={'tags': tags}, label='Record temporary worker identity for recovery')
        saved = _read(transport, worker.nic_id, NETWORK_API)
        if not _same((saved.get('tags') or {}).get('egakumi-worker-principal'), principal):
            raise ValueError('The recovery identity of the temporary worker could not be read back')
        if worker.purpose == RECEIPT:
            operation_phase = 'grant-receipt-role'
            _grant_role(worker, transport, sleep=sleep)
        operation_phase = 'run-worker-task'
        yield worker
    except BaseException as error:
        operation_failure = _failure_detail(operation_phase, error)
        raise
    finally:
        cleanup_phase = 'verify-network-interface'

        def report_phase(phase):
            nonlocal cleanup_phase
            cleanup_phase = phase

        try:
            _cleanup(worker, transport, sleep=sleep, report_phase=report_phase)
        except Exception as error:
            failure = _failure_detail(cleanup_phase, error)
            record = {**worker.receipt(), 'temporaryResourcesRemoved': False, 'workerCleanupFailure': failure}
            message = f'Temporary Linux worker cleanup did not finish ({cleanup_phase}, {failure["code"]})'
            if operation_failure:
                record['workerOperationFailure'] = operation_failure
                message += f'; worker operation failed at {operation_phase} ({operation_failure["code"]})'
            save(record)
            raise ValueError(message + '; recover the recorded worker') from None
        record = {**worker.receipt(), 'temporaryResourcesRemoved': True}
        if operation_failure:
            record['workerOperationFailure'] = operation_failure
        save(record)


def recover_receipt(config, transport, record, *, sleep=time.sleep):
    if record.get('temporaryResourcesRemoved') is True or not record.get('workerAttempt'):
        return
    worker = Worker(config, record.get('workerPurpose'), record.get('workerAttempt'),
                    _parse_time(record.get('workerExpiry')), record.get('workerBlobAttempt', ''))
    if any(record.get(key) != value for key, value in worker.receipt().items()):
        raise ValueError('The interrupted build receipt belongs to another worker')
    _cleanup(worker, transport, sleep=sleep)


def _inventory(path, api, transport):
    query = path + '?api-version=' + api
    for _ in range(20):
        body = _checked(transport, 'GET', query, label='List temporary worker resources', allowed=(200, 404))
        yield from body.get('value', [])
        if not body.get('nextLink'):
            return
        link = urlsplit(body['nextLink'])
        if link.scheme != 'https' or link.netloc != 'management.azure.com' or not _same(link.path, path) or link.fragment:
            raise ValueError('Build worker inventory continuation is outside the selected resource group')
        query = link.path + '?' + link.query
    raise ValueError('Build worker inventory exceeded its page limit')


def recover_workers(config, transport, *, stop_active=False, sleep=time.sleep):
    """元の端末の記録に頼らず、期限切れの所有ワーカーをAzureから確認・回収する。"""
    provider = _group(config, 'maint') + '/providers/'
    identities = _group(config, 'id') + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities'
    sources = [(provider + 'Microsoft.Network/networkInterfaces', NETWORK_API, 'nic_id', _validate_nic),
               (provider + 'Microsoft.Compute/virtualMachines', COMPUTE_API, 'vm_id',
                lambda worker, vm: _validate_vm(worker, vm, cleanup=True)),
               (provider + 'Microsoft.Compute/disks', DISK_API, 'disk_id', _validate_disk),
               (identities, IDENTITY_API, 'identity_id', _validate_identity)]
    candidates = {}
    for path, api, id_attribute, validate in sources:
        resource_prefix = {'identity_id': 'id-', 'nic_id': 'nic-'}.get(id_attribute, 'vm-')
        prefixes = tuple(resource_prefix + _worker_prefix(config, kind).casefold() for kind in ('build', 'receipt'))
        for item in _inventory(path, api, transport):
            tags = item.get('tags') or {}
            if tags.get('egakumi-worker') and str(item.get('name', '')).casefold().startswith(prefixes):
                blob = tags.get('egakumi-worker-blob-attempt', '')
                candidate = Worker(config, tags['egakumi-worker'], tags.get('egakumi-worker-attempt', ''),
                                   _parse_time(tags.get('egakumi-worker-expiry')), '' if blob == 'none' else blob)
                if not _same(item.get('id'), getattr(candidate, id_attribute)):
                    raise ValueError('An inventoried temporary worker resource could not be verified')
                validate(candidate, item)
                if candidate.attempt in candidates and candidate != candidates[candidate.attempt]:
                    raise ValueError('The inventoried resources disagree about the temporary worker')
                candidates[candidate.attempt] = candidate
    active = removed = 0
    for worker in candidates.values():
        if not stop_active and worker.expiry > datetime.now(timezone.utc):
            active += 1
            continue
        _cleanup(worker, transport, sleep=sleep)
        removed += 1
    return {'active': active, 'removed': removed}
