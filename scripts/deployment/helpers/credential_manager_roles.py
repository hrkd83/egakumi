"""Coreで定義したCredential Manager接続ロールの識別子と権限を照合する。"""
import json
from uuid import UUID

from .paths import REPOSITORY


ROLE_NAMES = {'broker': 'Credential Manager Broker', 'reconcile': 'Credential Manager Reconciliation'}


def role_ids(config, foundation):
    prefix = f"/subscriptions/{config['subscriptionId']}/providers/Microsoft.Authorization/roleDefinitions/"
    values = foundation.get('credentialManagerRoleIds')
    try:
        if not isinstance(values, dict) or values.keys() != ROLE_NAMES.keys():
            raise ValueError
        for value in values.values():
            suffix = value[len(prefix):]
            if (value[:len(prefix)].casefold() != prefix.casefold()
                    or UUID(suffix).int == 0 or str(UUID(suffix)) != suffix.casefold()):
                raise ValueError
        if len({value.casefold() for value in values.values()}) != len(ROLE_NAMES):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValueError('The Core Credential Manager role definitions are required') from None
    return values


def verify_role_definitions(config, foundation, read):
    ids = role_ids(config, foundation)
    scope = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['svc']}"
    actions = json.loads((REPOSITORY / 'infra/config/credential-manager-role-actions.json').read_text(encoding='utf-8'))
    for purpose, role_id in ids.items():
        body = read(role_id + '?api-version=2022-04-01')
        properties = body.get('properties', {})
        permissions = properties.get('permissions', [])
        if (str(body.get('id', '')).casefold() != role_id.casefold()
                or properties.get('roleName') != f"{config['resourceStem']} {ROLE_NAMES[purpose]}"
                or properties.get('type') != 'CustomRole'
                or [str(item).casefold() for item in properties.get('assignableScopes', [])] != [scope.casefold()]
                or len(permissions) != 1
                or sorted(str(value).casefold() for value in permissions[0].get('actions', []))
                    != sorted(value.casefold() for value in actions[purpose])
                or any(permissions[0].get(field) for field in ('notActions', 'dataActions', 'notDataActions'))):
            raise ValueError('Credential Manager connection role permissions differ from the Core contract')
    return ids
