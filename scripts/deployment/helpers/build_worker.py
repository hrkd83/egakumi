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

from ..arm_response import require_success
from .configuration import load_ssh_public_key
from .paths import REPOSITORY, local_paths, private_parent
from .private_permissions import protect_new_path
from .subnet_names import subnet_resource_id
from .tags import resource_tags


BUILD_WORKER_SIZE = 'Standard_D2as_v6'
BUILD_WORKER_IMAGE = {'publisher': 'Canonical', 'offer': 'ubuntu-24_04-lts',
                      'sku': 'server', 'version': '24.04.202610160'}
COMPUTE_API = '2024-07-01'
NETWORK_API = '2024-05-01'
DISK_API = '2024-03-02'
ROLE_API = '2022-04-01'
ACR_WRITER = '2a1e307c-b015-4ebd-883e-5b7698a07328'
BLOB_READER = '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
RECEIPT = 'certificate-receipt'
PURPOSES = {'certificate-jobs', 'credential-broker', 'portal', 'gateway-audit-relay', 'gateway-audit-index', RECEIPT}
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
    return f"vm-{config['resourceStem']}-{kind}-"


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
        return _worker_prefix(self.config, kind) + self.attempt[:16]

    @property
    def vm_id(self):
        return _group(self.config, 'maint') + '/providers/Microsoft.Compute/virtualMachines/' + self.name

    @property
    def nic_id(self):
        return _group(self.config, 'maint') + '/providers/Microsoft.Network/networkInterfaces/' + self.name + '-nic'

    @property
    def disk_id(self):
        return _group(self.config, 'maint') + '/providers/Microsoft.Compute/disks/' + self.name + '-os'

    @property
    def command_id(self):
        return self.vm_id + '/runCommands/work'

    @property
    def tags(self):
        return {**resource_tags(self.config, 'maint', deployment='script'),
                'egakumi-worker': self.purpose, 'egakumi-worker-attempt': self.attempt,
                'egakumi-worker-expiry': _format_time(self.expiry), 'egakumi-worker-blob-attempt': self.blob_attempt or 'none'}

    @property
    def scope(self):
        stem = self.config['resourceStem'].replace('-', '')
        if self.purpose == RECEIPT:
            return _group(self.config, 'svc') + f'/providers/Microsoft.Storage/storageAccounts/st{stem}cert/blobServices/default/containers/certificate-jobs'
        return _group(self.config, 'svc') + '/providers/Microsoft.ContainerRegistry/registries/acr' + stem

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
                'workerBlobAttempt': self.blob_attempt, 'workerId': self.vm_id, 'temporaryRoleId': self.role_id,
                'commandId': self.command_id}


def _owns(worker, body):
    tags = body.get('tags') or {}
    required = ('azd-product', 'azd-env-name', 'egakumi-worker', 'egakumi-worker-attempt',
                'egakumi-worker-expiry', 'egakumi-worker-blob-attempt')
    if any(tags.get(key) != worker.tags[key] for key in required):
        raise ValueError('The build worker ownership tags do not match the selected attempt')


def _validate_nic(worker, nic):
    _owns(worker, nic)
    items = (nic.get('properties') or {}).get('ipConfigurations') or []
    if len(items) != 1:
        raise ValueError('The build worker NIC does not match the isolated subnet')
    props = items[0].get('properties') or {}
    if props.get('publicIPAddress') or not _same((props.get('subnet') or {}).get('id'), subnet_resource_id(worker.config, 'build')):
        raise ValueError('The build worker NIC does not match the isolated subnet')


def _validate_vm(worker, vm):
    _owns(worker, vm)
    props = vm.get('properties') or {}
    disk = (props.get('storageProfile') or {}).get('osDisk') or {}
    nics = (props.get('networkProfile') or {}).get('networkInterfaces') or []
    disk_id = (disk.get('managedDisk') or {}).get('id')
    if (len(nics) != 1 or not _same(nics[0].get('id'), worker.nic_id)
            or (disk_id is None and disk.get('name') != worker.name + '-os')
            or (disk_id is not None and not _same(disk_id, worker.disk_id))
            or disk.get('osType') != 'Linux' or disk.get('deleteOption') != 'Delete'
            or (props.get('storageProfile') or {}).get('dataDisks')
            or (vm.get('identity') or {}).get('type') != 'SystemAssigned'):
        raise ValueError('The temporary Linux VM has unexpected disks, interfaces, or identity')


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
    return {'location': worker.config['location'], 'tags': worker.tags, 'identity': {'type': 'SystemAssigned'},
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


def _cleanup(worker, transport, *, sleep):
    nic = _read(transport, worker.nic_id, NETWORK_API)
    vm = _read(transport, worker.vm_id, COMPUTE_API)
    if nic:
        _validate_nic(worker, nic)
    if vm:
        _validate_vm(worker, vm)
    assignment = _read(transport, worker.role_id, ROLE_API)
    if assignment:
        principal = ((vm.get('identity') or {}).get('principalId')
                     or (nic.get('tags') or {}).get('egakumi-worker-principal'))
        if not _guid(principal):
            raise ValueError('The orphaned build worker role principal could not be verified')
        _validate_assignment(worker, assignment, principal)
        try:
            _remove(transport, worker.role_id, ROLE_API, sleep=sleep)
        except (OSError, RuntimeError, ValueError):
            # Preserve the identity and tags for the next recovery while stopping
            # compute that could still obtain a token when RBAC is unavailable.
            if vm:
                _checked(transport, 'POST', worker.vm_id + '/deallocate?api-version=' + COMPUTE_API,
                         label='Stop a temporary Linux worker with a pending access revocation', allowed=(200, 202, 204))
            raise
    if vm:
        _remove(transport, worker.vm_id, COMPUTE_API, sleep=sleep)
    remaining = _read(transport, worker.nic_id, NETWORK_API)
    if remaining:
        _validate_nic(worker, remaining)
        _remove(transport, worker.nic_id, NETWORK_API, sleep=sleep)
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
        if not disk:
            return
        _remove(transport, worker.disk_id, DISK_API, sleep=sleep)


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


def _grant_role(worker, transport, principal, *, sleep):
    _checked(transport, 'PUT', worker.role_id + '?api-version=' + ROLE_API,
             body={'properties': worker.assignment(principal)}, label='Grant the worker its temporary data role')
    assignment = _wait(transport, worker.role_id, ROLE_API, bool, sleep=sleep, timeout=60)
    _validate_assignment(worker, assignment, principal)


def grant_push_role(worker, transport, *, sleep):
    """イメージ作成の完了後、同じ一時VMのIDにだけACR権限を付ける。"""
    if worker.purpose == RECEIPT or datetime.now(timezone.utc) >= worker.expiry:
        raise ValueError('The temporary build worker cannot enter image push')
    vm = _read(transport, worker.vm_id, COMPUTE_API)
    _validate_vm(worker, vm)
    nic = _read(transport, worker.nic_id, NETWORK_API)
    _validate_nic(worker, nic)
    identity = vm.get('identity') or {}
    principal = identity.get('principalId')
    if (not _guid(principal) or not _same(identity.get('tenantId'), worker.config['tenantId'])
            or not _same(nic.get('tags', {}).get('egakumi-worker-principal'), principal)):
        raise ValueError('The temporary push identity could not be verified')
    _grant_role(worker, transport, principal, sleep=sleep)


@contextmanager
def worker_session(config, transport, purpose, *, save, blob_attempt='', sleep=time.sleep, create_key=None):
    """隔離済みのワーカーを用意し、証跡受領のときだけ読取権限を準備する。"""
    worker = Worker(config, purpose, uuid4().hex, datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=80), blob_attempt)
    public_key = (create_key or _key)(config)
    save(worker.receipt())
    try:
        nic_body = {'location': config['location'], 'tags': worker.tags,
                    'properties': {'enableAcceleratedNetworking': True,
                        'ipConfigurations': [{'name': 'private', 'properties': {'privateIPAllocationMethod': 'Dynamic',
                        'subnet': {'id': subnet_resource_id(config, 'build')}}}]}}
        nic_path = worker.nic_id + '?api-version=' + NETWORK_API
        _checked(transport, 'PUT', nic_path, body=nic_body, label='Create a private interface for the temporary worker')
        nic = _wait(transport, worker.nic_id, NETWORK_API,
                    lambda item: (item.get('properties') or {}).get('provisioningState') == 'Succeeded', sleep=sleep)
        _validate_nic(worker, nic)
        _checked(transport, 'PUT', worker.vm_id + '?api-version=' + COMPUTE_API,
                 body=_vm(worker, public_key), label='Create a temporary Linux worker')
        vm = _wait(transport, worker.vm_id, COMPUTE_API,
                   lambda item: (item.get('properties') or {}).get('provisioningState') == 'Succeeded', sleep=sleep, timeout=600)
        _validate_vm(worker, vm)
        disk = _read(transport, worker.disk_id, DISK_API)
        if not _same(disk.get('managedBy'), worker.vm_id):
            raise ValueError('The attached temporary OS disk could not be confirmed')
        disk_path = worker.disk_id + '?api-version=' + DISK_API
        _checked(transport, 'PATCH', disk_path, body={'tags': worker.tags}, label='Record ownership of the temporary OS disk')
        disk = _wait(transport, worker.disk_id, DISK_API,
                     lambda item: (item.get('tags') or {}).get('egakumi-worker-attempt') == worker.attempt,
                     sleep=sleep, timeout=60)
        _validate_disk(worker, disk)
        principal = (vm.get('identity') or {}).get('principalId')
        if not _guid(principal) or not _same((vm.get('identity') or {}).get('tenantId'), config['tenantId']):
            raise ValueError('The temporary Linux worker identity could not be verified')
        _ready(worker, transport, sleep=sleep)
        tags = {**worker.tags, 'egakumi-worker-principal': principal}
        _checked(transport, 'PATCH', nic_path, body={'tags': tags}, label='Record temporary worker identity for recovery')
        saved = _read(transport, worker.nic_id, NETWORK_API)
        if not _same((saved.get('tags') or {}).get('egakumi-worker-principal'), principal):
            raise ValueError('The recovery identity of the temporary worker could not be read back')
        if worker.purpose == RECEIPT:
            _grant_role(worker, transport, principal, sleep=sleep)
        yield worker
    finally:
        try:
            _cleanup(worker, transport, sleep=sleep)
        except Exception:
            save({**worker.receipt(), 'temporaryResourcesRemoved': False})
            raise ValueError('Temporary Linux worker cleanup did not finish; recover the recorded worker') from None
        save({**worker.receipt(), 'temporaryResourcesRemoved': True})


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
    sources = [('Microsoft.Network/networkInterfaces', NETWORK_API, 'nic_id', _validate_nic),
               ('Microsoft.Compute/virtualMachines', COMPUTE_API, 'vm_id', _validate_vm),
               ('Microsoft.Compute/disks', DISK_API, 'disk_id', _validate_disk)]
    prefixes = tuple(_worker_prefix(config, kind).casefold() for kind in ('build', 'receipt'))
    candidates = {}
    for path, api, id_attribute, validate in sources:
        for item in _inventory(provider + path, api, transport):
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
