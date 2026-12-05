"""構築出力から作る Windows 保守台帳の形式と対象資源を検証する。"""
import re
from uuid import UUID


GUID = r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
SELECTOR = r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}'
SQL_ALIASES = ('credentials', 'portal')


def _guid(value):
    return isinstance(value, str) and re.fullmatch(GUID, value) and UUID(value).int != 0


def validate_inventory(inventory):
    """保守台帳の各エントリーを構築済み資源の種類とサブスクリプションに限定する。"""
    if (not isinstance(inventory, dict) or inventory.get('schemaVersion') != 1
            or not _guid(inventory.get('subscriptionId')) or not _guid(inventory.get('tenantId'))
            or not _guid(inventory.get('managementPrincipalId'))):
        raise ValueError('A complete constructed-resource maintenance inventory is required')
    scope = '/subscriptions/' + inventory['subscriptionId'] + '/resourceGroups/'

    def resource(value, provider):
        pattern = re.escape(scope) + r'[A-Za-z0-9._()-]+/providers/' + re.escape(provider) + '/' + SELECTOR
        if not isinstance(value, str) or not re.fullmatch(pattern, value, re.IGNORECASE):
            raise ValueError('Maintenance inventory contains an invalid or foreign resource scope')

    resource(inventory.get('managementVmId'), 'Microsoft.Compute/virtualMachines')
    if not isinstance(inventory.get('sqlDatabases'), list) or len(inventory['sqlDatabases']) > len(SQL_ALIASES):
        raise ValueError('Constructed SQL maintenance targets are invalid')
    sql_aliases, sql_ids = set(), set()
    for database in inventory['sqlDatabases']:
        if (not isinstance(database, dict) or set(database) != {'alias', 'id'}
                or database.get('alias') not in SQL_ALIASES):
            raise ValueError('Use only the two constructed SQL database aliases')
        pattern = (re.escape(scope) + r'[A-Za-z0-9._()-]+/providers/Microsoft\.Sql/servers/'
                   + r'[a-z0-9][a-z0-9-]{0,61}[a-z0-9]/databases/' + SELECTOR)
        target = database.get('id')
        if (not isinstance(target, str) or not re.fullmatch(pattern, target, re.IGNORECASE)
                or target.rsplit('/', 1)[-1].casefold() in ('master', 'tempdb', 'model', 'msdb')
                or database['alias'] in sql_aliases or target.casefold() in sql_ids):
            raise ValueError('The SQL inventory contains a duplicate, foreign or system database')
        sql_aliases.add(database['alias'])
        sql_ids.add(target.casefold())
    for family, provider in (('applications', 'Microsoft.App/containerApps'),
                             ('jobs', 'Microsoft.App/jobs'), ('environments', 'Microsoft.App/managedEnvironments')):
        if not isinstance(inventory.get(family), list):
            raise ValueError('Maintenance inventory lacks constructed ACA target families')
        for value in inventory[family]:
            resource(value, provider)
    workspace = inventory.get('workspace')
    if not isinstance(workspace, dict) or not _guid(workspace.get('customerId')):
        raise ValueError('The constructed workspace query identity is required')
    resource(workspace.get('id'), 'Microsoft.OperationalInsights/workspaces')
    if not isinstance(inventory.get('auditStorage'), list):
        raise ValueError('Constructed audit container targets are required')
    for account in inventory['auditStorage']:
        if not isinstance(account, dict):
            raise ValueError('Constructed audit container targets are invalid')
        resource(account.get('id'), 'Microsoft.Storage/storageAccounts')
        if (not re.fullmatch(r'[a-z0-9]{3,24}', account['id'].rsplit('/', 1)[-1])
                or not isinstance(account.get('containers'), list)
                or not all(isinstance(name, str) and re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', name)
                           for name in account['containers'])):
            raise ValueError('Constructed audit account or container targets are invalid')
    return inventory
