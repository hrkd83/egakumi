"""一時ビルド環境のリソース世代とARM操作を合成する。"""

import copy
import json
from uuid import UUID


CREATED = '2026-01-01T00:00:00.1234567Z'
DIGEST = 'sha256:' + 'a' * 64
LOCAL_IMAGE_ID = 'sha256:' + 'b' * 64
PRINCIPAL = str(UUID(int=81, version=4))
CLIENT = str(UUID(int=82, version=4))


def reply(body=None, status=200):
    return {'statusCode': status, 'body': copy.deepcopy(body or {})}


def registry(targets, created=CREATED):
    return {'id': targets['registryId'], 'sku': {'name': 'Premium'}, 'properties': {
        'creationDate': created, 'loginServer': targets['registryServer'], 'publicNetworkAccess': 'Disabled',
        'adminUserEnabled': False, 'anonymousPullEnabled': False, 'networkRuleBypassOptions': 'None',
        'dataEndpointEnabled': True, 'roleAssignmentMode': 'AbacRepositoryPermissions',
        'policies': {'azureADAuthenticationAsArmPolicy': {'status': 'enabled'}},
    }}


class BuildArm:
    def __init__(self, config, targets, source_hash, marker, *, failed=False, pending=False,
                 cleanup_failed=False, lost_submit=False, isolation_failed=False, disk_cleanup_failed=False, push_failed=False):
        self.config, self.targets, self.source_hash, self.marker = config, targets, source_hash, marker
        self.failed, self.pending = failed, pending
        self.cleanup_failed, self.lost_submit = cleanup_failed, lost_submit
        self.isolation_failed = isolation_failed
        self.disk_cleanup_failed, self.push_failed = disk_cleanup_failed, push_failed
        self.calls, self.resources = [], {}

    @property
    def present(self):
        return set(self.resources)

    def request(self, method, path, body=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        target = path.split('?')[0]
        if method == 'GET':
            if target == self.targets['registryId']:
                return reply(registry(self.targets))
            if target.endswith('/networkInterfaces'):
                return reply({'value': [value for key, value in self.resources.items() if '/networkInterfaces/' in key]})
            if target.endswith('/virtualMachines'):
                return reply({'value': [value for key, value in self.resources.items()
                                        if '/virtualMachines/' in key and '/runCommands/' not in key]})
            if target.endswith('/disks'):
                return reply({'value': [value for key, value in self.resources.items() if '/disks/' in key]})
            if target.endswith('/userAssignedIdentities'):
                return reply({'value': [value for key, value in self.resources.items() if '/userAssignedIdentities/' in key]})
            if target in self.resources:
                return reply(self.resources[target])
            return reply({'error': {'code': 'ResourceNotFound'}}, 404)
        if method == 'PATCH' and ('/networkInterfaces/' in target or '/disks/' in target):
            self.resources[target]['tags'] = copy.deepcopy(body['tags'])
            return reply(status=200)
        if method == 'POST' and target.endswith('/deallocate'):
            return reply(status=202)
        if method == 'PUT':
            value = copy.deepcopy(body)
            value.update(id=target, name=target.rsplit('/', 1)[-1])
            properties = value.setdefault('properties', {})
            properties['provisioningState'] = 'Succeeded'
            if '/roleAssignments/' in target:
                properties['scope'] = target.split('/providers/Microsoft.Authorization/', 1)[0]
            elif '/userAssignedIdentities/' in target:
                value['type'] = 'Microsoft.ManagedIdentity/userAssignedIdentities'
                value['properties'] = {'principalId': PRINCIPAL, 'clientId': CLIENT, 'tenantId': self.config['tenantId']}
            elif '/runCommands/' in target:
                value['type'] = 'Microsoft.Compute/virtualMachines/runCommands'
                isolation = target.endswith('/verify-isolation')
                pushing = target.endswith('/push')
                status = ('Failed' if self.isolation_failed else 'Succeeded') if isolation else (
                    'Failed' if pushing and self.push_failed or not pushing and self.failed else
                    'Running' if not pushing and self.pending else 'Succeeded')
                if status == 'Failed':
                    result = {'status': 'failed', 'stage': 'image-push' if pushing else 'image-build'}
                elif pushing:
                    result = {'status': 'built', 'sourceSha256': self.source_hash, 'imageDigest': DIGEST}
                else:
                    result = {'status': 'local-image', 'sourceSha256': self.source_hash, 'imageId': LOCAL_IMAGE_ID}
                properties['instanceView'] = {'executionState': status, 'exitCode': 1 if status == 'Failed' else 0,
                                              'output': self.marker + json.dumps(result)}
            elif '/virtualMachines/' in target:
                identities = value['identity']['userAssignedIdentities']
                for identity_id in identities:
                    linked = self.resources[identity_id]['properties']
                    identities[identity_id] = {key: linked[key] for key in ('principalId', 'clientId')}
                disk = properties['storageProfile']['osDisk']
                disk_id = target.split('/virtualMachines/', 1)[0] + '/disks/' + disk['name']
                disk['osType'] = 'Linux'
                disk['managedDisk']['id'] = disk_id
                self.resources[disk_id] = {'id': disk_id, 'name': disk['name'], 'managedBy': target,
                                           'properties': {'diskState': 'Attached', 'osType': 'Linux'}}
            self.resources[target] = value
            if self.lost_submit and target.endswith('/runCommands/work'):
                raise TimeoutError('lost response')
            return reply(status=201)
        if method == 'DELETE':
            if (self.cleanup_failed and '/roleAssignments/' in target
                    or self.disk_cleanup_failed and '/disks/' in target):
                return reply(status=403)
            found = self.resources.pop(target, None)
            if found and '/virtualMachines/' in target and '/runCommands/' not in target:
                for resource in list(self.resources):
                    if resource.startswith(target + '/runCommands/'):
                        del self.resources[resource]
                properties = found['properties']
                self.resources.pop(properties['networkProfile']['networkInterfaces'][0]['id'], None)
                disk_id = properties['storageProfile']['osDisk']['managedDisk']['id']
                if self.disk_cleanup_failed:
                    self.resources[disk_id].pop('managedBy')
                    self.resources[disk_id]['properties']['diskState'] = 'Unattached'
                else:
                    self.resources.pop(disk_id, None)
            return reply(status=204)
        raise AssertionError('Unexpected synthetic build worker operation')
