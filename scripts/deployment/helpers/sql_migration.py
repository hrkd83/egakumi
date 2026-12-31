"""配備時だけ対象DBのスキーマIDを有効にし、DBA本人の接続で回収する。"""

from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
import ipaddress
import json
import re
import socket
import struct
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from . import sql_foundation
from .credential_image import checked, checked_response
from .registry_naming import registry_name


APP_API = '2025-01-01'
SQL_DRIVER = 'ODBC Driver 18 for SQL Server'
SQL_TOKEN_ATTRIBUTE = 1256
TERMINAL = {'Succeeded', 'Failed', 'Stopped', 'Degraded', 'Canceled', 'Cancelled'}
ATTEMPT_VARIABLE = 'EGAKUMI_SQL_MIGRATION_ATTEMPT'
ATTEMPT_PROPERTY = 'egakumi-sql-migration-attempt'


class RecoveryUnconfirmed(ValueError):
    """SQLの一時権限を削除したと確認できない状態。"""


@dataclass(frozen=True)
class Migration:
    server_id: str
    server_host: str
    database: str
    job_id: str
    environment_id: str
    identity: dict
    construction: bool = False

    @property
    def database_id(self):
        return self.server_id + '/databases/' + self.database

    @property
    def sid(self):
        return UUID(self.identity['clientId']).bytes_le


def _verified_identity(config, transport, purpose, identity=None):
    if identity is None:
        name = f"id-{config['resourceStem']}-{purpose}"
        group = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['id']}"
        resource_id = group + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/' + name
        current = checked(transport, 'GET', resource_id + '?api-version=2023-01-31', label='Read Core SQL identity')
        identity = {**(current.get('properties') or {}), 'id': current.get('id'), 'name': current.get('name')}
    identity = sql_foundation.identity_binding(config, identity, purpose)
    sql_foundation.verify_identity(config, identity, transport, checked)
    return identity


def target(config, component, transport, identity=None):
    """回収時もローカルの配備記録に頼らず、現在の基盤とIDの世代を照合する。"""
    alias, purpose, job, environment = {
        'gateway': ('credentials', 'credential-schema', 'schema', '-broker'),
        'portal': ('portal', 'portal-schema', 'psql', ''),
    }[component]
    stem = config['resourceStem']
    subscription = '/subscriptions/' + config['subscriptionId']
    group = subscription + '/resourceGroups/' + config['resourceGroupNames']['svc']
    identity = _verified_identity(config, transport, purpose, identity)
    selected = Migration(group + '/providers/Microsoft.Sql/servers/sql-' + stem,
                         f'sql-{stem}.database.windows.net', f'sqldb-{stem}-{alias}',
                         group + f'/providers/Microsoft.App/jobs/caj-{stem}-{job}',
                         group + f'/providers/Microsoft.App/managedEnvironments/cae-{stem}{environment}', identity)
    construction = sql_foundation.verify_database(config, selected.server_id, selected.server_host,
                                                  selected.database_id, transport, checked)
    return replace(selected, construction=construction is True)


class NetworkDenied(ValueError):
    """指定したSQLへの暗号化接続で確認できたネットワーク拒否。生のODBC応答は保持しない。"""

    def __init__(self, code, address=None):
        super().__init__('Azure SQL rejected the selected network path')
        self.code = code
        self.address = address


def _network_error(error):
    message = str(error)
    if '(47073)' in message:
        return NetworkDenied(47073)
    matches = set(re.findall(r"Client with IP address '([0-9.]+)' is not allowed", message))
    if '(40615)' in message and len(matches) == 1:
        return NetworkDenied(40615, matches.pop())
    return ValueError('SQL DBA connection failed. Check TCP 1433, DNS, TLS and Entra sign-in')


@contextmanager
def dba_connection(config, selected):
    """通常は非公開経路。構築時も固定のSQLホストとDBA本人の認証を使う。"""
    from ..lifecycle import run

    try:
        import pyodbc
    except ImportError:
        raise ValueError('Install pyodbc and Microsoft ODBC Driver 18 on the approved SQL DBA host') from None
    try:
        addresses = socket.getaddrinfo(selected.server_host, 1433, type=socket.SOCK_STREAM)
        if selected.construction:
            from .construction_sql import public_ipv4, server_id
            if (selected.server_id != server_id(config)
                    or selected.server_host != 'sql-' + config['resourceStem'] + '.database.windows.net'
                    or selected.database not in {'sqldb-' + config['resourceStem'] + '-' + alias
                                                 for alias in ('credentials', 'portal')} or not addresses):
                raise ValueError('Check the selected construction SQL target')
            for row in addresses:
                public_ipv4(row[4][0])
        elif not addresses or any(not ipaddress.ip_address(row[4][0]).is_private for row in addresses):
            raise ValueError('The selected SQL hostname must resolve through the approved private path')
        account = run(['az', 'account', 'show', '--subscription', config['subscriptionId'], '-o', 'json'])
        if (account.get('environmentName') != 'AzureCloud'
                or account.get('tenantId', '').casefold() != config['tenantId'].casefold()
                or (account.get('user') or {}).get('type') != 'user'):
            raise ValueError('Sign in as the selected tenant DBA on the approved SQL deployment host')
        token = run(['az', 'account', 'get-access-token', '--tenant', config['tenantId'], '--resource',
                     'https://database.windows.net/', '-o', 'json']).get('accessToken')
        if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', token):
            raise ValueError('Azure CLI did not return a current Azure SQL token')
        if SQL_DRIVER not in pyodbc.drivers():
            raise ValueError('Install Microsoft ODBC Driver 18 on the approved SQL DBA host')
        pyodbc.pooling = False
        encoded = token.encode('utf-16-le')
        attributes = {SQL_TOKEN_ATTRIBUTE: struct.pack('<I', len(encoded)) + encoded}
        try:
            connection = pyodbc.connect(
                f'Driver={{{SQL_DRIVER}}};Server=tcp:{selected.server_host},1433;Database={selected.database};'
                'Encrypt=yes;TrustServerCertificate=no;ConnectRetryCount=0;',
                attrs_before=attributes, autocommit=True, timeout=15)
        except pyodbc.Error as error:
            raise _network_error(error) from None
        with closing(connection):
            connection.timeout = 40
            yield connection
    except (pyodbc.Error, socket.gaierror):
        raise ValueError('SQL DBA connection or operation failed on the approved path') from None


@contextmanager
def migration_window(config, selected, *, connect=dba_connection):
    """同一DBを別端末から操作しても、付与と回収の作業を重ねない。"""
    with connect(config, selected) as connection, closing(connection.cursor()) as cursor:
        cursor.execute('SELECT DB_NAME(), USER_NAME()')
        observed = cursor.fetchone()
        if not observed or tuple(observed) != (selected.database, 'dbo'):
            raise ValueError('The selected Entra DBA must connect as dbo in the intended application database')
        cursor.execute("""SET NOCOUNT ON;
            DECLARE @result int;
            EXEC @result = sp_getapplock @Resource=N'egakumi-release-sql-authority', @LockMode='Exclusive',
                @LockOwner='Session', @LockTimeout=0, @DbPrincipal='dbo';
            SELECT @result;""")
        if cursor.fetchone()[0] < 0:
            raise ValueError('Another SQL migration or recovery owns the selected database')
        yield cursor


def _existing(cursor, selected):
    name = selected.identity['name']
    cursor.execute('SELECT name, sid, type FROM sys.database_principals WHERE name=? OR sid=?', name, selected.sid)
    principals = [(row[0], bytes(row[1] or b''), row[2]) for row in cursor.fetchall()]
    if principals and principals != [(name, selected.sid, 'E')]:
        raise ValueError('The SQL migration principal name or SID belongs to a different user')
    return bool(principals)


def _grant(cursor, selected, attempt):
    name = selected.identity['name']
    # Both the identifier and binary GUID are derived from the verified Core UAMI.
    cursor.execute(f"""SET XACT_ABORT ON;
        BEGIN TRANSACTION;
        CREATE USER [{name}] WITH SID=0x{selected.sid.hex()}, TYPE=E;
        ALTER ROLE [db_owner] ADD MEMBER [{name}];
        EXEC sys.sp_addextendedproperty @name=N'{ATTEMPT_PROPERTY}', @value=?;
        COMMIT TRANSACTION;""", attempt)
    cursor.execute('SELECT IS_ROLEMEMBER(N\'db_owner\', ?)', name)
    if cursor.fetchone()[0] != 1:
        raise ValueError('The temporary database permission could not be verified')


def _revoke(cursor, selected):
    existing = _existing(cursor, selected)
    name = selected.identity['name']
    # Commit the denial first. Worker exit or session termination can be delayed.
    deny = f"IF IS_ROLEMEMBER(N'db_owner', N'{name}') = 1 ALTER ROLE [db_owner] DROP MEMBER [{name}]; DENY CONNECT TO [{name}];" if existing else ''
    cursor.execute(f"""SET XACT_ABORT ON;
        BEGIN TRANSACTION;
        {deny}
        IF EXISTS (SELECT 1 FROM sys.extended_properties WHERE class=0 AND name=N'{ATTEMPT_PROPERTY}')
            EXEC sys.sp_dropextendedproperty @name=N'{ATTEMPT_PROPERTY}';
        COMMIT TRANSACTION;""")
    identity_sids = (selected.sid, UUID(selected.identity['principalId']).bytes_le)
    def remaining_sessions():
        cursor.execute('SELECT session_id FROM sys.dm_exec_sessions WHERE is_user_process=1 AND session_id<>@@SPID '
                       'AND (original_security_id IN (?, ?) OR security_id IN (?, ?))', *identity_sids, *identity_sids)
        return [row[0] for row in cursor.fetchall()]

    sessions = remaining_sessions()
    for session in sessions:
        # A session ID can be reused. Recheck the exact SID before KILL.
        if type(session) is not int or not 1 <= session <= 32767:
            raise ValueError('The SQL session inventory did not return a valid session identifier')
        cursor.execute(f"""IF EXISTS (SELECT 1 FROM sys.dm_exec_sessions
            WHERE session_id={session} AND (original_security_id IN (?, ?) OR security_id IN (?, ?))) KILL {session};""",
                       *identity_sids, *identity_sids)
    if sessions:
        deadline = time.monotonic() + 40
        while remaining_sessions():
            if time.monotonic() >= deadline:
                raise ValueError('A SQL migration connection is still rolling back')
            time.sleep(2)
    if existing:
        cursor.execute(f'DROP USER [{name}];')
    if _existing(cursor, selected):
        raise ValueError('The temporary SQL migration user remains after recovery')


def _job(transport, selected, *, missing=False):
    job = checked(transport, 'GET', selected.job_id + '?api-version=' + APP_API,
                  allowed=(200, 404) if missing else (200,), label='Read selected SQL migration job')
    if not job:
        return None
    props, identity = job.get('properties', {}), job.get('identity', {})
    ids = identity.get('userAssignedIdentities') or {}
    if (job.get('id', '').casefold() != selected.job_id.casefold()
            or (props.get('environmentId') or props.get('managedEnvironmentId') or '').casefold()
               != selected.environment_id.casefold()
            or identity.get('type') != 'UserAssigned'
            or {value.casefold() for value in ids} != {selected.identity['id'].casefold()}
            or props.get('configuration', {}).get('triggerType') != 'Manual'):
        raise ValueError('The SQL migration job differs from the selected environment or identity')
    return job


def _execution_name(row, path):
    name = row.get('name')
    identifier = row.get('id')
    if name is None and isinstance(identifier, str):
        name = identifier.rsplit('/', 1)[-1]
    if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9-]+', name)
            or identifier is not None and (not isinstance(identifier, str)
                or identifier.casefold() != (path + '/' + name).casefold())):
        raise ValueError('SQL migration execution belongs to another job')
    return name


def _executions(transport, selected):
    path = selected.job_id + '/executions'
    query = path + '?api-version=' + APP_API
    executions = {}
    for _ in range(20):
        body = checked(transport, 'GET', query, label='List selected SQL migration executions')
        if not isinstance(body.get('value'), list):
            raise ValueError('SQL migration execution inventory could not be verified')
        for item in body['value']:
            executions[_execution_name(item, path)] = item.get('properties', {})
        link = body.get('nextLink')
        if not link:
            return executions
        link = urlsplit(link)
        if (link.scheme != 'https' or link.netloc != 'management.azure.com' or link.fragment
                or link.path.casefold() != path.casefold()):
            raise ValueError('SQL migration execution continuation belongs to another job')
        query = link.path + '?' + link.query
    raise ValueError('SQL migration execution inventory exceeded its page limit')


def _active_executions(transport, selected):
    return [f'{selected.job_id}/executions/{name}' for name, props in _executions(transport, selected).items()
            if props.get('status') not in TERMINAL]


def _runtime_identities(config, selected, transport):
    bindings = ({'PORTAL_SQL_RUNTIME': 'portal-pull'} if selected.database.endswith('-portal') else
                {'SQL_RUNTIME': 'credential-broker', 'SQL_RECONCILE': 'credential-reconcile'})
    identities = {prefix: _verified_identity(config, transport, purpose) for prefix, purpose in bindings.items()}
    client_ids = [UUID(identity['clientId']) for identity in [selected.identity, *identities.values()]]
    if len(set(client_ids)) != len(client_ids) or any(client_id.int == 0 for client_id in client_ids):
        raise ValueError('Core SQL migration and runtime identities must have distinct nonzero client IDs')
    return identities


def _template(config, selected, job, runtime_identities, image_digest, action, attempt):
    portal = selected.database.endswith('-portal')
    repo = 'portal' if portal else 'credential-broker'
    image = f"{registry_name(config['resourceStem'])}.azurecr.io/{repo}@{image_digest}"
    expected_command = (['node', '--conditions=react-server', '--experimental-strip-types', 'scripts/migrate-auth.ts']
                        if portal else ['python', '-m', 'credential_broker.cli'])
    sql_prefix = 'PORTAL_SQL' if portal else 'AZURE_SQL'
    expected_env = {f'{sql_prefix}_SERVER': selected.server_host, f'{sql_prefix}_DATABASE': selected.database,
                    'AZURE_CLIENT_ID': selected.identity['clientId']}
    for prefix, identity in runtime_identities.items():
        expected_env.update({f'{prefix}_CLIENT_ID': identity['clientId'], f'{prefix}_USER_NAME': identity['name']})
    if portal:
        expected_env.update(NODE_ENV='production', AZURE_TENANT_ID=config['tenantId'],
                            PORTAL_SQL_AUTH='managed-identity', PORTAL_CANONICAL_SQL_SERVER=selected.server_host,
                            PORTAL_CANONICAL_SQL_DATABASE=selected.database)
    allowed = set(expected_env) | (set() if portal else {'BROKER_PROFILES_JSON'})
    template = job['properties'].get('template') or {}
    containers = template.get('containers') or []
    if len(containers) != 1 or template.get('initContainers') or template.get('volumes'):
        raise ValueError('The SQL migration job must use its single prepared container')
    container = containers[0]
    args = container.get('args') or []
    env = container.get('env') or []
    defined = {item.get('name'): item.get('value') for item in env}
    if (container.get('name') != 'schema' or container.get('image') != image
            or not re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest or '')
            or container.get('command') != expected_command or args != ([] if portal else [action])
            or any(item.get('secretRef') or not isinstance(item.get('name'), str)
                   or not isinstance(item.get('value'), str) for item in env)
            or len(defined) != len(env) or defined.keys() != allowed
            or any(defined.get(key) != value for key, value in expected_env.items())):
        raise ValueError('The SQL migration job does not match its prepared image, command, database or identity')
    try:
        if not portal and not isinstance(json.loads(defined['BROKER_PROFILES_JSON']), dict):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError('The SQL migration job has invalid profile metadata') from None
    resources = container.get('resources') or {}
    return {'containers': [{'name': 'schema', 'image': image, 'command': expected_command, 'args': args,
                            'env': [{'name': key, 'value': value} for key, value in defined.items()]
                            + [{'name': ATTEMPT_VARIABLE, 'value': attempt}],
                            'resources': {key: resources[key] for key in ('cpu', 'memory', 'ephemeralStorage')
                                          if resources.get(key) not in (None, '')}}]}


def _start(transport, selected, template, attempt, *, sleep=time.sleep, monotonic=time.monotonic):
    response = transport.request('POST', selected.job_id + '/start?api-version=' + APP_API, template)
    body = checked_response(response, allowed=(200, 202), label='Start selected SQL migration job')
    path = selected.job_id + '/executions'
    if body:
        return _execution_name(body, path)
    location = next((value for key, value in (response.get('headers') or {}).items() if key.lower() == 'location'), '')
    location = urlsplit(location)
    if (location.scheme == 'https' and location.netloc == 'management.azure.com' and not location.fragment
            and location.path.casefold().startswith(path.casefold() + '/')):
        return _execution_name({'id': location.path}, path)
    # An opaque regional ARM operation URL does not identify a job execution.
    # The submitted nonce identifies that execution without a second start request.
    deadline = monotonic() + 90
    image = template['containers'][0]['image']
    while monotonic() < deadline:
        matches = []
        for name, properties in _executions(transport, selected).items():
            containers = (properties.get('template') or {}).get('containers') or []
            if (len(containers) == 1 and containers[0].get('image') == image
                    and any(item.get('name') == ATTEMPT_VARIABLE and item.get('value') == attempt
                            for item in containers[0].get('env') or [])):
                matches.append(name)
        if len(matches) > 1:
            raise ValueError('Multiple SQL migration executions matched a single start request')
        if matches:
            return matches[0]
        sleep(5)
    raise ValueError('The SQL migration start was accepted but its execution remains unconfirmed')


def _stop(transport, selected, *, sleep=time.sleep, monotonic=time.monotonic):
    if not _job(transport, selected, missing=True):
        return
    active = _active_executions(transport, selected)
    for item in active:
        checked(transport, 'POST', item + '/stop?api-version=' + APP_API,
                allowed=(200, 202, 204, 404, 409), label='Stop selected SQL migration execution')
    if active:
        deadline = monotonic() + 90
        while _active_executions(transport, selected):
            if monotonic() >= deadline:
                raise ValueError('A stopped SQL migration execution has not reached a terminal state')
            sleep(5)


def _cleanup(cursor, selected, transport):
    try:
        _revoke(cursor, selected)
    finally:
        _stop(transport, selected)


def recover(config, selected, transport, *, open_window=migration_window):
    """DBAが別の端末から、接続を再開せず対象DBの一時権限を回収する。"""
    with open_window(config, selected) as cursor:
        _cleanup(cursor, selected, transport)


def run_migration(config, component, transport, identity, prepare, wait, *, image_digest, action='migrate'):
    """Gateway、Portalの選択済み基盤で移行を実行する。"""
    return migrate(config, target(config, component, transport, identity), transport, prepare, wait,
                   image_digest=image_digest, action=action)


def migrate(config, selected, transport, prepare, wait, *, image_digest, action='migrate', open_window=migration_window):
    """移行を終え、短期権限を回収できた場合だけ続く本体配備を許可する。"""
    try:
        with open_window(config, selected) as cursor:
            # 強制終了後の再開では、前回のSQLユーザーと実行を先に回収します。
            _cleanup(cursor, selected, transport)
            prepare()
            attempt = uuid4().hex
            identities = _runtime_identities(config, selected, transport)
            template = _template(config, selected, _job(transport, selected), identities, image_digest, action, attempt)
            try:
                _grant(cursor, selected, attempt)
                wait(config, _start(transport, selected, template, attempt), transport)
            finally:
                try:
                    _cleanup(cursor, selected, transport)
                except Exception:
                    raise RecoveryUnconfirmed from None
    except RecoveryUnconfirmed:
        # The original session (and its database lock) may be gone after failover.
        # Retry recovery from a fresh DBA session. The failed deploy still stops.
        try:
            recover(config, selected, transport, open_window=open_window)
        except Exception:
            raise ValueError('SQL migration recovery is unconfirmed; run recover-sql-migration for this application') from None
        raise ValueError('SQL migration stopped and access was recovered; retry the application deployment') from None
