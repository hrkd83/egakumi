"""App配備の実出力を、保護されたWindows保守対象台帳へ記録する。"""
from __future__ import annotations

from copy import deepcopy
import json

from .credential_broker_lifecycle import broker_environment_id
from .log_privacy import audit_storage_account_name, foundry_audit_collectors
from .management_inventory import validate_inventory
from .paths import REPOSITORY, local_paths
from .portal_resources import resource_names as portal_resource_names
from .private_permissions import check_private_permissions


COMPUTE_API = '2024-07-01'
APP_API = '2025-01-01'
SQL_API = '2023-08-01'
FIXED_KEYS = ('schemaVersion', 'subscriptionId', 'tenantId', 'managementVmId',
              'managementPrincipalId', 'workspace', 'auditStorage')
FAMILIES = {'applicationIds': 'applications', 'jobIds': 'jobs', 'environmentIds': 'environments',
            'sqlDatabaseIds': 'sqlDatabases'}
SQL_ALIASES = {'gateway': 'credentials', 'portal': 'portal'}


def expected_maintenance_environments(config, state):
    """構築記録にあるBroker環境と、Portal環境の固定IDを対応付ける。"""
    stem = config['resourceStem']
    portal = ('/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + config['resourceGroupNames']['svc']
              + '/providers/Microsoft.App/managedEnvironments/cae-' + stem)
    outputs = state['outputs']
    portal_output = outputs.get('portal')
    if portal_output is not None and (not isinstance(portal_output, dict)
            or portal_output.get('environmentName') != 'cae-' + stem):
        raise ValueError('The Portal maintenance environment differs from its constructed scope')
    broker = outputs.get('brokerPlatform')
    gateway = broker_environment_id(config)
    if (not isinstance(broker, dict) or broker.get('environmentName') != 'cae-' + stem + '-broker'
            or str(broker.get('environmentId', '')).casefold() != gateway.casefold()):
        raise ValueError('The Broker maintenance environment differs from its constructed scope')
    return {'portal': portal, 'gateway': gateway}


def matches_maintenance_environment(properties, environment):
    """App／Jobの親環境の別名フィールドも、全て同じIDであることを確認する。"""
    if not isinstance(properties, dict):
        return False
    references = [properties[key] for key in ('environmentId', 'managedEnvironmentId') if properties.get(key)]
    return bool(references) and all(str(value).casefold() == environment.casefold() for value in references)


def _expected_targets(config):
    """期待名は取り違え検出だけに使い、出力がないIDを補って配備しない。"""
    stem = config['resourceStem']
    base = '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + config['resourceGroupNames']['svc'] + '/providers/Microsoft.App/'
    sql = '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + config['resourceGroupNames']['svc'] + '/providers/Microsoft.Sql/servers/sql-' + stem + '/databases/sqldb-' + stem + '-'
    return {
        'gateway': {
            'applicationIds': [base + 'containerApps/ca-' + stem + '-credentials'],
            'jobIds': [base + 'jobs/caj-' + stem + '-schema', base + 'jobs/caj-' + stem + '-recon'],
            'environmentIds': [broker_environment_id(config)],
            'sqlDatabaseIds': [sql + 'credentials'],
        },
        'portal': {
            'applicationIds': [base + 'containerApps/ca-' + stem + '-portal'],
            'jobIds': [base + 'jobs/' + portal_resource_names(config)['schemaJob']],
            'environmentIds': [base + 'managedEnvironments/cae-' + stem],
            'sqlDatabaseIds': [sql + 'portal'],
        },
    }


def management_client_inventory(config, state):
    """旧stateを推定で補わず、今回の構築出力と一致した内部inventoryだけを返す。"""
    if (not isinstance(state, dict) or any(state.get(key) != config[key]
            for key in ('subscriptionId', 'tenantId', 'resourceStem'))):
        raise ValueError('The management client deployment state differs from the selected configuration')
    value = state.get('outputs', {}).get('managementClientInventory')
    if not isinstance(value, dict) or not value:
        raise ValueError('The management client inventory is required. Complete infrastructure deployment')
    try:
        candidate = deepcopy(value)
        sql_databases = candidate.get('sqlDatabases')
        cli_groups = []
        if isinstance(sql_databases, list):
            for database in sql_databases:
                if isinstance(database, dict) and 'resourceGroup' in database:
                    cli_groups.append((database, database.pop('resourceGroup')))
        value = validate_inventory(candidate)
        # Azure CLI can annotate nested ARM IDs. Compare its extra field only after validating the ID.
        for database, resource_group in cli_groups:
            id_group = database['id'].split('/', 5)[4]
            if not isinstance(resource_group, str) or resource_group.casefold() != id_group.casefold():
                raise ValueError('The Azure CLI SQL resource group differs from its resource ID')
    except (ValueError, RuntimeError, TypeError, KeyError):
        raise ValueError('The provisioned management client inventory is invalid') from None
    vm = ('/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + config['resourceGroupNames']['maint']
          + '/providers/Microsoft.Compute/virtualMachines/vm-' + config['resourceStem'] + '-management')
    if (value['subscriptionId'] != config['subscriptionId'] or value['tenantId'] != config['tenantId']
            or value['managementVmId'].casefold() != vm.casefold()):
        raise ValueError('The constructed management client identity differs from the selected environment')
    environments = expected_maintenance_environments(config, state)
    if {item.casefold() for item in value['environments']} != {
            item.casefold() for item in environments.values()}:
        raise ValueError('The constructed Portal and Broker environments are both required in the maintenance inventory')
    allowed = _expected_targets(config)
    for output, family in FAMILIES.items():
        expected = {target.casefold() for component in allowed.values() for target in component[output]}
        ids = [item['id'] for item in value[family]] if family == 'sqlDatabases' else value[family]
        if any(target.casefold() not in expected for target in ids):
            raise ValueError('The management client inventory includes an unrelated constructed target')
        if family == 'sqlDatabases' and any(item['id'].casefold() != allowed[
                next(component for component, alias in SQL_ALIASES.items() if alias == item['alias'])][output][0].casefold()
                for item in value[family]):
            raise ValueError('The SQL database alias does not match its exact constructed database')
    monitor = '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + config['resourceGroupNames']['monitor'] + '/providers/'
    if (value['workspace']['id'].casefold() != (monitor + 'Microsoft.OperationalInsights/workspaces/log-' + config['resourceStem']).casefold()
            or any(not account['id'].casefold().startswith((monitor + 'Microsoft.Storage/storageAccounts/').casefold())
                   for account in value['auditStorage'])):
        raise ValueError('The management client inventory differs from the constructed monitoring group')
    outputs = state['outputs']
    constructed_vm = outputs.get('managementVm', {})
    monitoring = outputs.get('monitoring', {})
    storage = outputs.get('auditStorage', {})
    if (not isinstance(constructed_vm, dict) or not isinstance(monitoring, dict) or not isinstance(storage, dict)
            or str(constructed_vm.get('id', '')).casefold() != value['managementVmId'].casefold()
            or str(constructed_vm.get('principalId', '')).casefold() != value['managementPrincipalId'].casefold()
            or str(monitoring.get('workspaceId', '')).casefold() != value['workspace']['id'].casefold()
            or monitoring.get('workspaceCustomerId') != value['workspace']['customerId']
            or not isinstance(storage.get('containerIds'), list)):
        raise ValueError('Management client identity and monitoring targets require matching infrastructure deployment outputs')
    expected_accounts = {}
    collectors = ('collectPlatform', 'collectDocumentIntelligence', *(archive['key'] for archive in foundry_audit_collectors(config)))
    for collector in collectors:
        account_id = monitor + 'Microsoft.Storage/storageAccounts/' + audit_storage_account_name(
            config['resourceStem'], collector, document_region=config['documentIntelligenceLocation'])
        actual = storage.get(collector, {})
        if not isinstance(actual, dict) or str(actual.get('id', '')).casefold() != account_id.casefold():
            raise ValueError('The audit Storage output differs from its exact constructed resource')
        expected_accounts[actual['id'].casefold()] = set()
    for container_id in storage['containerIds']:
        if not isinstance(container_id, str):
            raise ValueError('Constructed audit container output is invalid')
        matched = [account for account in expected_accounts if container_id.casefold().startswith(account + '/blobservices/default/containers/')]
        if len(matched) != 1 or '/' in container_id.split('/containers/', 1)[-1]:
            raise ValueError('An audit container output refers to another constructed Storage scope')
        expected_accounts[matched[0]].add(container_id.rsplit('/', 1)[-1])
    observed_accounts = {account['id'].casefold(): set(account['containers']) for account in value['auditStorage']}
    if len(value['auditStorage']) != len(expected_accounts) or observed_accounts != expected_accounts:
        raise ValueError('The management client audit inventory differs from its exact constructed containers')
    return value


def _merge_outputs(config, inventory, outputs, component):
    if component not in SQL_ALIASES:
        raise ValueError('Select the Gateway or Portal management client construction phase')
    metadata = outputs.get('managementMaintenance') if isinstance(outputs, dict) else None
    if not isinstance(metadata, dict) or set(metadata) != set(FAMILIES):
        raise ValueError('Successful app deployment management maintenance outputs are required')
    inventory = deepcopy(validate_inventory(inventory))
    expected = _expected_targets(config)[component]
    additions = []
    for output, family in FAMILIES.items():
        ids = metadata[output]
        if not isinstance(ids, list):
            raise ValueError('App maintenance target output must be a constructed-resource array')
        if output == 'environmentIds' and (len(ids) != 1 or not isinstance(ids[0], str)
                or ids[0].casefold() != expected[output][0].casefold()):
            raise ValueError('An app maintenance output must identify its exact constructed ACA environment')
        if output == 'sqlDatabaseIds' and (len(ids) != 1 or not isinstance(ids[0], str)
                or ids[0].casefold() != expected[output][0].casefold()):
            raise ValueError('The app SQL output must identify its exact constructed user database')
        for target in ids:
            if (not isinstance(target, str) or target.casefold() not in {item.casefold() for item in expected[output]}):
                raise ValueError('An app maintenance output refers to another constructed scope')
            if family == 'sqlDatabases':
                alias = SQL_ALIASES[component]
                existing = [item for item in inventory[family] if item['alias'] == alias]
                if existing and any(item['id'].casefold() != target.casefold() for item in existing):
                    raise ValueError('A prior SQL alias points to a different construction target')
                if not existing:
                    inventory[family].append({'alias': alias, 'id': target})
            elif target.casefold() not in {item.casefold() for item in inventory[family]}:
                inventory[family].append(target)
            additions.append(target)
    return validate_inventory(inventory), list(dict.fromkeys(additions))


def update_management_client_assets(config, state, outputs, transport, *, component, repository=REPOSITORY):
    """構築対象とWindows VMの所有・用途を照合し、ローカル保護台帳を更新する。"""
    # Local imports keep the shared lifecycle free of a helper import cycle.
    from ..lifecycle import protected_json
    from .credential_image import checked
    inventory = management_client_inventory(config, state)
    workspace = local_paths(config, repository)
    checkpoint = workspace.checked(workspace.state / 'management-client-inventory.json')
    if checkpoint.exists():
        check_private_permissions(checkpoint.parent, directory=True)
        check_private_permissions(checkpoint)
        try:
            previous = json.loads(checkpoint.read_text(encoding='utf-8'))
            prior = previous['inventory']
            validate_inventory(prior)
            if any(prior.get(key) != inventory.get(key) for key in FIXED_KEYS):
                raise ValueError('Prior maintenance inventory belongs to another construction instance')
            prior_state = {**state, 'outputs': {**state['outputs'], 'managementClientInventory': prior}}
            inventory = management_client_inventory(config, prior_state)
        except (ValueError, TypeError, KeyError, RuntimeError):
            raise ValueError('The prior protected management client inventory could not be reconciled') from None
    inventory, additions = _merge_outputs(config, inventory, outputs, component)
    tags = {'azd-product': config['productName'], 'azd-env-name': config['environmentName']}
    expected_environment = expected_maintenance_environments(config, state)[component]

    def owned(body, resource_id, resource_type):
        if (not isinstance(body, dict) or str(body.get('id', '')).casefold() != resource_id.casefold()
                or str(body.get('type', '')).casefold() != resource_type.casefold()
                or not isinstance(body.get('tags'), dict) or any(body['tags'].get(key) != value for key, value in tags.items())):
            raise ValueError('The management client target ownership could not be verified')

    for target in additions:
        is_sql = '/providers/microsoft.sql/' in target.casefold()
        body = checked(transport, 'GET', target + '?api-version=' + (SQL_API if is_sql else APP_API),
                       label='Verify constructed maintenance target')
        owned(body, target, 'Microsoft.Sql/servers/databases' if is_sql else 'Microsoft.App/' + target.rsplit('/', 2)[-2])
        if is_sql:
            if body.get('properties', {}).get('status') != 'Online':
                raise ValueError('A constructed SQL maintenance database is not online')
            server = target.rsplit('/databases/', 1)[0]
            policy = checked(transport, 'GET', server + '/connectionPolicies/default?api-version=' + SQL_API,
                             label='Verify fixed SQL maintenance connection policy')
            if (str(policy.get('id', '')).casefold() != (server + '/connectionPolicies/default').casefold()
                    or policy.get('properties', {}).get('connectionType') != 'Proxy'):
                raise ValueError('SQL maintenance requires the constructed TCP1433 Proxy policy')
        else:
            properties = body.get('properties', {})
            if properties.get('provisioningState') != 'Succeeded':
                raise ValueError('A constructed ACA maintenance target is not ready')
            if '/managedenvironments/' not in target.casefold() and not matches_maintenance_environment(properties, expected_environment):
                raise ValueError('The app or job is outside the constructed ACA environment')
    vm = inventory['managementVmId']
    body = checked(transport, 'GET', vm + '?api-version=' + COMPUTE_API, label='Verify management client VM identity')
    owned(body, vm, 'Microsoft.Compute/virtualMachines')
    if (body.get('properties', {}).get('provisioningState') != 'Succeeded'
            or body.get('properties', {}).get('storageProfile', {}).get('osDisk', {}).get('osType') != 'Windows'
            or body.get('identity', {}).get('principalId', '').casefold() != inventory['managementPrincipalId'].casefold()):
        raise ValueError('The management VM instance identity differs from the constructed client inventory')
    protected_json(checkpoint, {'schemaVersion': 1, 'inventory': inventory, 'runtimeVerified': False})
    return {'inventoryRecorded': True, 'runtimeVerified': False}
