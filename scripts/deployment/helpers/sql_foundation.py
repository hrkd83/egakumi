"""Coreで選択した専用DBとマネージドIDをアプリ配備へ渡す。"""
from uuid import UUID


def _same(left, right):
    return isinstance(left, str) and left.casefold() == right.casefold()


def _guid(value):
    try:
        parsed = UUID(value)
        return parsed.int > 0 and _same(value, str(parsed))
    except (TypeError, ValueError, AttributeError):
        return False


def database_binding(config, output, alias, *, server_key):
    stem = config['resourceStem']
    subscription = '/subscriptions/' + config['subscriptionId']
    service_group = subscription + '/resourceGroups/' + config['resourceGroupNames']['svc']
    server_id = service_group + '/providers/Microsoft.Sql/servers/sql-' + stem
    database_name = f'sqldb-{stem}-{alias}'
    database_id = server_id + '/databases/' + database_name
    if (output.get(server_key) != f'sql-{stem}.database.windows.net'
            or not _same(output.get(server_key + 'Id'), server_id)
            or output.get('databaseName') != database_name
            or not _same(output.get('databaseId'), database_id)):
        raise ValueError('The database differs from the selected Core foundation')
    return server_id, database_name, database_id


def identity_binding(config, identity, purpose):
    name = f"id-{config['resourceStem']}-{purpose}"
    group = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['id']}"
    identity_id = group + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/' + name
    if (not isinstance(identity, dict) or not _same(identity.get('id'), identity_id)
            or identity.get('name') != name or any(not _guid(identity.get(key)) for key in ('clientId', 'principalId'))):
        raise ValueError('The SQL identity differs from the selected Core foundation')
    return identity


def verify_identity(config, expected, transport, checked):
    body = checked(transport, 'GET', expected['id'] + '?api-version=2023-01-31', label='Read Core SQL identity')
    properties = body.get('properties', {})
    if (not _same(body.get('id'), expected['id']) or body.get('name') != expected['name']
            or not _same(properties.get('tenantId'), config['tenantId'])
            or any(not _same(properties.get(key), expected[key]) for key in ('clientId', 'principalId'))):
        raise ValueError('The Core SQL identity has changed; verify the contained SQL user')


def verify_server(config, server_id, server_host, server):
    properties = server.get('properties', {})
    admin = properties.get('administrators') or {}
    if (not _same(server.get('id'), server_id) or properties.get('fullyQualifiedDomainName') != server_host
            or admin.get('principalType') != 'Group'
            or not _same(admin.get('sid'), config['sqlAdministration']['entraDbaGroupId'])
            or not _same(admin.get('tenantId'), config['tenantId']) or admin.get('azureADOnlyAuthentication') is not True):
        raise ValueError('Core SQL must use the selected Entra DBA group')


def verify_database(config, server_id, server_host, database_id, transport, checked):
    server = checked(transport, 'GET', server_id + '?$expand=administrators/activedirectory&api-version=2023-08-01',
                     label='Read Core SQL server')
    verify_server(config, server_id, server_host, server)
    construction = server['properties'].get('publicNetworkAccess') != 'Disabled'
    if construction:
        from .construction_sql import require_open
        require_open(config, transport, server_id)
    database = checked(transport, 'GET', database_id + '?api-version=2023-08-01', label='Read Core application database')
    if not _same(database.get('id'), database_id) or database.get('properties', {}).get('status') != 'Online':
        raise ValueError('The selected Core database must be online before the schema job starts')
    return construction
