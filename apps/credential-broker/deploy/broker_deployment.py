"""Gateway配備で使うSQL初期化ジョブとBrokerの起動完了を確認する。"""
from __future__ import annotations

import copy
import json
import re
import subprocess
import time

from deployment.helpers.credential_image import checked, source_bundle
from deployment.helpers.credential_broker_lifecycle import broker_environment_id, broker_https_ingress, uses_broker_environment
from deployment.helpers import credential_oidc_identity
from deployment.helpers.credential_pools import broker_session_settings, logical_profiles, resource_names
from deployment.helpers.paths import REPOSITORY
from deployment.helpers.responses_catalog import BROKER_ENV, WEBSOCKET_ENV, prefer_websockets
from deployment.helpers.sql_migration import run_migration

APP_API = "2025-01-01"
BROKER_MODULE = REPOSITORY / 'apps/credential-broker/deploy/broker.bicep'


class _ReadOnly:
    """Broker のバックアップ対象だけをリソース ID で照合し、経路確認も GET に限定する。"""

    def __init__(self, transport, *, snapshot=None):
        self.transport = transport
        self.snapshot = snapshot

    def request(self, method, path, body=None, headers=None):
        if method != 'GET' or body is not None:
            raise ValueError('Broker preparation must remain read-only')
        response = self.transport.request(method, path, headers=headers)
        if self.snapshot is not None:
            target = path.split('?', 1)[0]
            if response.get('statusCode') == 200 and not target.endswith('/revisions'):
                found = response.get('body', {}).get('id')
                if not isinstance(found, str) or found.lower() != target.lower():
                    raise ValueError('Existing Broker foundation response differs from the requested resource')
            self.snapshot[path] = copy.deepcopy(response)
        return response


def _preserve_websocket_preference(config, env, transport, *, config_path):
    if WEBSOCKET_ENV not in env:
        return False
    # APIM の関連一覧などには単一のリソース ID がない。経路専用の照合を通し、バックアップに含めない。
    if (env[WEBSOCKET_ENV].get('secretRef') or env[WEBSOCKET_ENV].get('value') != 'true'
            or not prefer_websockets(config, _ReadOnly(transport), config_path=config_path)):
        raise ValueError('Synchronize the Responses catalog before preserving its WebSocket preference')
    return True


def prepare_broker_only_update(config, state, transport, *, config_path=None):
    """現在の設定と実資源を照合し、Broker・SQLジョブだけの更新入力を作ります。"""
    # Gateway全体の配備と同じ基盤照合を再利用します。実行時importで循環を避けます。
    from deployment.deploy_gateway import foundation_inputs, verify_foundation
    from deployment.helpers.gateway_obo_identity import deployment_settings, runtime_environment
    snapshot = {}
    reader = _ReadOnly(transport, snapshot=snapshot)
    foundation = foundation_inputs(config, state)
    verify_foundation(config, foundation, reader)
    names, scope = resource_names(config), group_scope(config)
    runtime = foundation['runtimeIdentity']
    runtime_id = runtime['id']
    graph_obo = deployment_settings(config, state)
    expected_obo = runtime_environment(graph_obo)
    identity_ids = {runtime_id.lower()}
    if graph_obo:
        obo_id = graph_obo['managedIdentityResourceId']
        obo_identity = checked(reader, 'GET', obo_id + '?api-version=2023-01-31',
            label='Read dedicated Graph OBO identity').get('properties', {})
        if (obo_id.lower() in identity_ids | {foundation[key]['id'].lower() for key in ('schemaIdentity', 'reconcileIdentity')}
                or obo_identity.get('tenantId', '').lower() != config['tenantId'].lower()
                or obo_identity.get('clientId', '').lower() != graph_obo['managedIdentityClientId'].lower()
                or obo_identity.get('principalId', '').lower() != graph_obo['managedIdentityPrincipalId'].lower()):
            raise ValueError('The Graph OBO identity differs from the verified dedicated identity')
        identity_ids.add(obo_id.lower())
    oidc_identity = credential_oidc_identity.deployment_settings(config, state)
    credential_oidc_identity.verify_identity(oidc_identity, reader)
    if oidc_identity:
        identity_ids.add(oidc_identity['id'].lower())
    app_id = scope + '/providers/Microsoft.App/containerApps/' + names['application']
    app = checked(reader, 'GET', app_id + '?api-version=' + APP_API, label='Read existing Broker application')
    props = app.get('properties', {})
    containers = props.get('template', {}).get('containers', [])
    existing_identity_ids = {key.lower() for key in app.get('identity', {}).get('userAssignedIdentities', {})}
    if (app.get('id', '').lower() != app_id.lower() or props.get('provisioningState') != 'Succeeded'
            or props.get('latestReadyRevisionName') != props.get('latestRevisionName')
            or len(containers) != 1
            or existing_identity_ids != identity_ids
            or not uses_broker_environment(props, foundation['brokerEnvironmentId'])):
        raise ValueError('The existing Broker must be ready with its verified runtime identity')
    environment = props.get('configuration', {})
    if environment.get('activeRevisionsMode') != 'Single':
        raise ValueError('Broker-only update preserves the single-revision release contract')
    expected_host = names['application'] + '.' + foundation['brokerEnvironmentDomain']
    if broker_https_ingress(props, foundation['brokerEnvironmentId']).get('fqdn') != expected_host:
        raise ValueError('Broker-only update cannot change the existing application endpoint')
    env_rows = containers[0].get('env', [])
    env = {item['name']: item for item in env_rows}
    if len(env) != len(env_rows):
        raise ValueError('Existing Broker environment has duplicate settings')
    profiles = logical_profiles(config)
    session = broker_session_settings(config)
    if json.loads(env.get('BROKER_PROFILES_JSON', {}).get('value', '{}')) != profiles:
        raise ValueError('Current credential tenant/client/pool profiles differ from the existing Broker')
    expected = {'AZURE_SQL_SERVER': foundation['sqlServer'], 'AZURE_SQL_DATABASE': names['database'],
        'AZURE_SUBSCRIPTION_ID': config['subscriptionId'], 'AZURE_RESOURCE_GROUP': config['resourceGroupNames']['svc'],
        'AZURE_TENANT_ID': config['tenantId'], 'AZURE_CLIENT_ID': runtime['clientId'],
        'APIM_NAME': foundation['apimName'], 'APIM_PRINCIPAL_ID': foundation['apimPrincipalId'],
        'BROKER_PUBLIC_ORIGIN': 'https://' + config['gateway']['publicHostName']}
    timing = {'idleTimeoutSeconds': 'BROKER_IDLE_TIMEOUT_SECONDS', 'absoluteLifetimeSeconds': 'BROKER_ABSOLUTE_LIFETIME_SECONDS',
        'rotationIntervalSeconds': 'BROKER_ROTATION_INTERVAL_SECONDS', 'rotationGraceSeconds': 'BROKER_ROTATION_GRACE_SECONDS',
        'rotationHandoffSeconds': 'BROKER_ROTATION_HANDOFF_SECONDS', 'rotationCandidateTtlSeconds': 'BROKER_ROTATION_CANDIDATE_TTL_SECONDS',
        'transactionLifetimeSeconds': 'BROKER_TRANSACTION_TTL_SECONDS', 'loginCallsPerMinute': 'BROKER_LOGIN_CALLS_PER_MINUTE'}
    expected.update({target: str(session[key]) for key, target in timing.items()})
    expected.update(expected_obo)
    expected.update(credential_oidc_identity.runtime_environment(oidc_identity))
    pii = foundation['piiMasking']
    pii_env = {'PII_COSMOS_ENDPOINT': pii['cosmosEndpoint'], 'PII_COSMOS_DATABASE': pii['database'],
               'PII_COSMOS_CONTAINER': pii['container'], 'PII_LANGUAGE_ENDPOINT': pii['languageEndpoint']}
    # A full Gateway deployment installs the settings atomically. The image-only
    # maintenance entry must preserve the settings of an already upgraded Broker.
    expected.update(pii_env)
    # イメージ単体の保守では配備済みの一覧をそのまま保持する。
    catalog = env.get(BROKER_ENV, {}).get('value')
    if not isinstance(catalog, str) or not catalog or env[BROKER_ENV].get('secretRef'):
        raise ValueError('Deploy the Gateway catalog before a Broker-only update')
    expected[BROKER_ENV] = catalog
    websocket = _preserve_websocket_preference(config, env, transport, config_path=config_path)
    if websocket:
        expected[WEBSOCKET_ENV] = 'true'
    if any(env.get(key, {}).get('value') != value for key, value in expected.items()):
        raise ValueError('Broker-only update cannot change existing connection or session settings')
    secrets_rows = environment.get('secrets', [])
    secrets = {item['name']: item for item in secrets_rows}
    if len(secrets) != len(secrets_rows):
        raise ValueError('Existing Broker has duplicate secret references')
    broker_uri = 'https://' + foundation['apimVaultName'] + '.vault.azure.net/secrets/core-credential-broker-key'
    shared_key = secrets.get('broker-key', {})
    if (env.get('BROKER_SHARED_KEY', {}).get('secretRef') != 'broker-key' or shared_key.get('value')
            or shared_key.get('keyVaultUrl') != broker_uri or shared_key.get('identity', '').lower() != runtime_id.lower()):
        raise ValueError('Existing Broker shared-key reference differs from the supported contract')
    if set(env) != set(expected) | {'BROKER_SHARED_KEY', 'BROKER_PROFILES_JSON'} or set(secrets) != {'broker-key'}:
        raise ValueError('Broker-only update cannot remove unrecognized environment or secret settings')
    database = scope + '/providers/Microsoft.Sql/servers/' + names['sqlServer'] + '/databases/' + names['database']
    db = checked(reader, 'GET', database + '?api-version=2023-08-01', label='Read existing credential database metadata')
    if db.get('id', '').lower() != database.lower() or db.get('properties', {}).get('status') != 'Online':
        raise ValueError('The existing credential database must remain online and unchanged')
    registry = checked(reader, 'GET', scope + '/providers/Microsoft.ContainerRegistry/registries/' + foundation['registryName']
        + '?api-version=2023-07-01', label='Read existing Broker registry')
    if registry.get('properties', {}).get('loginServer') != foundation['registryName'] + '.azurecr.io':
        raise ValueError('Existing Broker registry differs from the selected resource')
    old_image = containers[0].get('image', '')
    if not re.fullmatch(re.escape(registry['properties']['loginServer']) + r'/credential-broker@sha256:[a-f0-9]{64}',
                        old_image):
        raise ValueError('Existing Broker image must use the verified registry and immutable digest')
    for name in (names['schemaJob'], names['reconcileJob']):
        job = checked(reader, 'GET', scope + '/providers/Microsoft.App/jobs/' + name + '?api-version=' + APP_API,
            label='Read existing Broker job backup')
        if job.get('id', '').lower() != (scope + '/providers/Microsoft.App/jobs/' + name).lower():
            raise ValueError('Existing Broker job differs from the selected resource')
        identity = foundation['schemaIdentity'] if name == names['schemaJob'] else foundation['reconcileIdentity']
        if ({key.lower() for key in job.get('identity', {}).get('userAssignedIdentities', {})} != {identity['id'].lower()}
                or not uses_broker_environment(job.get('properties', {}), foundation['brokerEnvironmentId'])):
            raise ValueError('Existing Broker job identity or environment differs from the selected resource')
    revisions = checked(reader, 'GET', app_id + '/revisions?api-version=' + APP_API, label='Read existing Broker revision backups')
    if revisions.get('nextLink') or not isinstance(revisions.get('value'), list):
        raise ValueError('Broker revision backup inventory is incomplete')
    for revision in revisions['value']:
        rid = revision.get('id', '')
        if not rid.startswith(app_id + '/revisions/') or not re.fullmatch(r'[A-Za-z0-9-]+', rid.rsplit('/', 1)[-1]):
            raise ValueError('Existing Broker revisions have an unsupported identity')
        checked(reader, 'GET', rid + '?api-version=' + APP_API, label='Read existing Broker revision backup')
    scale = props.get('template', {}).get('scale', {})
    if any(type(scale.get(key)) is not int for key in ('minReplicas', 'maxReplicas')):
        raise ValueError('Existing Broker replica settings must be explicit')
    resources = containers[0].get('resources', {})
    cpu, memory = resources.get('cpu'), resources.get('memory')
    if type(cpu) not in (int, float) or {0.5: '1Gi', 1: '2Gi', 2: '4Gi'}.get(cpu) != memory:
        raise ValueError('Existing Broker CPU and memory do not match a supported resource pair')
    values = {'stem': config['resourceStem'], 'location': config['location'],
        'registryName': foundation['registryName'], 'runtimeIdentity': runtime, 'schemaIdentity': foundation['schemaIdentity'],
        'reconcileIdentity': foundation['reconcileIdentity'],
        'sqlServer': foundation['sqlServer'], 'database': foundation['databaseName'], 'profiles': profiles,
        'publicOrigin': expected['BROKER_PUBLIC_ORIGIN'], 'apimPrincipalId': foundation['apimPrincipalId'],
        'apimName': foundation['apimName'], 'brokerKeySecretUri': broker_uri, 'credentialOidcIdentity': oidc_identity,
        'piiMasking': pii, 'responsesCatalog': catalog, 'responsesWebSocketEnabled': websocket,
        'minReplicas': scale['minReplicas'], 'maxReplicas': scale['maxReplicas'],
        'cpu': str(cpu), 'memory': memory, 'imageDigest': '',
        'deployApplication': False, 'schemaAction': 'observe-schema', **{key: session[key] for key in timing}}
    _, source_hash = source_bundle()
    if graph_obo:
        values['graphObo'] = graph_obo
    return {'schemaVersion': 1, 'parameters': values, 'snapshot': snapshot, 'previousImage': old_image,
        'sourceSha256': source_hash, 'databaseId': database,
        'expectedCredentialInterruption': True, 'changesEntraOrPortal': False, 'changesModelCapacity': False}


def compile_broker_only_template():
    """既存のBicep CLIで単独モジュールを読み、Azureへ接続せずにコンパイルします。"""
    from setup.prepare_registration import bicep_executable
    result = subprocess.run([bicep_executable(), 'build', str(BROKER_MODULE), '--stdout', '--no-restore'],
        capture_output=True, text=True, encoding='utf-8', timeout=180)
    if result.returncode:
        raise ValueError('Current Broker-only template compilation failed')
    try:
        return json.loads(result.stdout)
    except (TypeError, ValueError):
        raise ValueError('Current Broker-only template compilation returned invalid JSON') from None


def _validate_broker_only_template(template):
    if not isinstance(template, dict):
        raise ValueError('Broker-only deployment requires the current compiled template')
    resources = template.get('resources', {})
    entries = list(resources.values()) if isinstance(resources, dict) else resources
    expected = {
        ('microsoft.app/jobs', "[format('caj-{0}-schema', parameters('stem'))]"): None,
        ('microsoft.app/containerapps', "[format('ca-{0}-credentials', parameters('stem'))]"):
            "[parameters('deployApplication')]",
        ('microsoft.app/jobs', "[format('caj-{0}-recon', parameters('stem'))]"):
            "[parameters('deployApplication')]",
    }
    if (not isinstance(entries, list) or len(entries) != 3
            or any(not isinstance(entry, dict) or not isinstance(entry.get('type'), str)
                   or not isinstance(entry.get('name'), str) for entry in entries)):
        raise ValueError('Broker-only deployment must contain only the existing app and two jobs')
    keys = [(entry['type'].lower(), entry['name']) for entry in entries]
    if (len(set(keys)) != 3 or any('scope' in entry or 'resources' in entry or 'copy' in entry for entry in entries)
            or any(key not in expected or entry.get('condition') != expected[key]
                   for key, entry in zip(keys, entries))):
        raise ValueError('Broker-only deployment must contain only the existing app and two jobs')
    # 名前だけでなく、Managed Identity、秘密参照、接続設定、ジョブコマンドも
    # 現在の管理資材から生成された内容に限定します。手渡しされたテンプレートを信頼しません。
    if template != compile_broker_only_template():
        raise ValueError('Broker-only deployment must use the unchanged current compiled module')


def _broker_response_for_comparison(response):
    """HTTPごとに変わる日時・相関ヘッダーを除き、実設定とETagを照合します。"""
    if not isinstance(response, dict):
        return None
    headers = response.get('headers', {})
    etag = next((value for key, value in headers.items() if key.casefold() == 'etag'), None) if isinstance(headers, dict) else None
    body = response.get('body')
    if (isinstance(body, dict) and str(body.get('type')).casefold()
            == 'microsoft.documentdb/databaseaccounts/sqldatabases/containers'):
        properties = body.get('properties')
        resource = properties.get('resource') if isinstance(properties, dict) else None
        if (isinstance(resource, dict) and resource.get('id') == 'receipts'
                and isinstance(resource.get('statistics'), list)):
            # 件数や使用量は読み取りの間にも変動する。バックアップには取得時の統計も残す。
            body = copy.deepcopy(body)
            del body['properties']['resource']['statistics']
    return {'statusCode': response.get('statusCode'), 'body': body, 'etag': etag}


def _broker_plan_matches(current, prepared):
    if not isinstance(current, dict) or not isinstance(prepared, dict):
        return False
    if ({key: value for key, value in current.items() if key != 'snapshot'}
            != {key: value for key, value in prepared.items() if key != 'snapshot'}):
        return False
    current_snapshot, prepared_snapshot = current.get('snapshot'), prepared.get('snapshot')
    if (not isinstance(current_snapshot, dict) or not isinstance(prepared_snapshot, dict)
            or current_snapshot.keys() != prepared_snapshot.keys()):
        return False
    return all(_broker_response_for_comparison(value) == _broker_response_for_comparison(prepared_snapshot[path])
               for path, value in current_snapshot.items())


def execute_broker_only_update(config, state, plan, template, transport, image_digest, *, backup, record,
                              read_schema_observation, sleep=time.sleep, timeout=1800, sql_migrate=run_migration,
                              config_path=None):
    """SQL観測→移行→対応版Brokerを配備し、APIMやCM・Portalには書き込みません。"""
    _validate_broker_only_template(template)
    if not all(callable(value) for value in (backup, record, read_schema_observation)):
        raise ValueError('Broker-only update requires protected backup, checkpoints and schema observation')
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', image_digest):
        raise ValueError('Broker-only update requires the current immutable image digest')
    if not _broker_plan_matches(prepare_broker_only_update(config, state, transport, config_path=config_path), plan):
        raise ValueError('Existing Broker resources or current source changed after preparation')
    backup(copy.deepcopy(plan))
    values = copy.deepcopy(plan['parameters'])
    values['imageDigest'] = image_digest
    scope, names = group_scope(config), resource_names(config)
    deployment = scope + '/providers/Microsoft.Resources/deployments/' + config['resourceStem'] + '-broker-only-update'
    deadline = time.monotonic() + timeout
    def deploy():
        path = deployment + '?api-version=2022-09-01'
        checked(transport, 'PUT', path, {'properties': {'mode': 'Incremental', 'template': template,
            'parameters': {key: {'value': value} for key, value in values.items()}}}, label='Deploy Broker-only release stage')
        while time.monotonic() < deadline:
            result = checked(transport, 'GET', path, label='Read Broker-only release stage')
            status = result.get('properties', {}).get('provisioningState')
            if status == 'Succeeded':
                return
            if status in ('Failed', 'Canceled'):
                raise ValueError('Broker-only release stage failed; inspect the protected checkpoint')
            sleep(10)
        raise ValueError('Broker-only release stage is still pending')
    def start():
        execution = None

        def wait(selected, name, arm):
            nonlocal execution
            wait_for_schema(selected, name, arm, timeout=max(1, deadline - time.monotonic()), sleep=sleep)
            execution = name

        sql_migrate(config, 'gateway', transport, values['schemaIdentity'], deploy, wait,
                    image_digest=image_digest, action=values['schemaAction'])
        return execution
    record('prepared', {'schemaMigrationStarted': False, 'applicationUpdated': False})
    execution = start()
    observed = read_schema_observation(config, execution)
    if (not isinstance(observed, dict) or observed.get('stage') != 'schema-snapshot'
            or type(observed.get('schemaVersion')) is not int or observed['schemaVersion'] not in (0, 1, 2, 3, 4)
            or type(observed.get('userTableCount')) is not int or observed['userTableCount'] < 0
            or type(observed.get('migrationTablePresent')) is not bool
            or (observed['schemaVersion'] == 0) != (observed['userTableCount'] == 0)
            or (observed['schemaVersion'] > 0) != observed['migrationTablePresent']
            or any(type(observed.get(key)) is not bool for key in ('transactionCallerColumn', 'sessionCallerColumn'))
            or (observed['schemaVersion'] == 4) != observed['transactionCallerColumn']
            or (observed['schemaVersion'] == 4) != observed['sessionCallerColumn']):
        raise ValueError('The successful observation job must supply verified pre-migration schema metadata')
    record('schema-before-migration', observed)
    values['schemaAction'] = 'migrate'
    record('schema-migration-starting', {'previousSchemaVersion': observed['schemaVersion'], 'forwardRecoveryRequired': True})
    execution = start()
    record('schema-migration-succeeded', {'execution': execution, 'forwardRecoveryRequired': True})
    values['deployApplication'] = True
    app_path = scope + '/providers/Microsoft.App/containerApps/' + names['application'] + '?api-version=' + APP_API
    current_app = transport.request('GET', app_path)
    if _broker_response_for_comparison(current_app) != _broker_response_for_comparison(plan['snapshot'].get(app_path)):
        raise ValueError('Existing Broker application changed during schema migration; application update stopped')
    deploy()
    wait_for_application(config, transport, sleep=sleep, timeout=max(1, deadline - time.monotonic()),
                         expected_catalog=values['responsesCatalog'], expected_websocket=values['responsesWebSocketEnabled'])
    deployed_app = checked(transport, 'GET', app_path, label='Verify current Broker image after readiness')
    deployed_containers = deployed_app.get('properties', {}).get('template', {}).get('containers', [])
    expected_image = values['registryName'] + '.azurecr.io/credential-broker@' + image_digest
    if len(deployed_containers) != 1 or deployed_containers[0].get('image') != expected_image:
        raise ValueError('The ready Broker application does not run the verified current image')
    from deployment.helpers.gateway_obo_identity import runtime_environment

    graph_obo = values.get('graphObo', {})
    oidc_identity = values.get('credentialOidcIdentity', {})
    expected_identities = {values['runtimeIdentity']['id'].lower()}
    if graph_obo:
        expected_identities.add(graph_obo['managedIdentityResourceId'].lower())
    if oidc_identity:
        expected_identities.add(oidc_identity['id'].lower())
    identities = deployed_app.get('identity', {}).get('userAssignedIdentities', {})
    expected_env = {**runtime_environment(graph_obo), **credential_oidc_identity.runtime_environment(oidc_identity)}
    expected_env[BROKER_ENV] = values['responsesCatalog']
    if values.get('responsesWebSocketEnabled'):
        expected_env[WEBSOCKET_ENV] = 'true'
    actual_env = [row for row in deployed_containers[0].get('env', []) if row['name'] in expected_env]
    if ({key.lower() for key in identities} != expected_identities or len(actual_env) != len(expected_env)
            or any(row.get('secretRef') for row in actual_env)
            or {row['name']: row.get('value') for row in actual_env} != expected_env):
        raise ValueError('The ready Broker application does not use the verified federated identities')
    record('application-ready', {'schemaVersion': 4, 'applicationUpdated': True})
    return {'status': 'ready', 'schemaVersion': 4, 'imageDigest': image_digest, 'apiPublicationPerformed': False,
        'changesEntraOrPortal': False, 'changesModelCapacity': False}


def wait_for_schema(config, execution_name, transport, *, timeout=900, sleep=time.sleep, monotonic=time.monotonic, progress=print):
    job = group_scope(config) + '/providers/Microsoft.App/jobs/' + resource_names(config)['schemaJob']
    if not isinstance(execution_name, str) or not re.fullmatch(r'[A-Za-z0-9-]+', execution_name):
        raise ValueError('SQL schema execution name is invalid')
    deadline = monotonic() + timeout
    notice = monotonic() + 60
    while monotonic() < deadline:
        current = checked(transport, 'GET', job + '/executions/' + execution_name + '?api-version=' + APP_API,
                          allowed=(200, 404), label='Read SQL schema execution')
        status = current.get('properties', {}).get('status')
        if status == "Succeeded":
            return
        if status in ("Failed", "Stopped", "Degraded"):
            raise ValueError("SQL schema job failed; the application was not updated")
        if monotonic() >= notice:
            progress('認証窓口: SQL初期化の完了を待っています。', flush=True)
            notice = monotonic() + 60
        sleep(10)
    raise ValueError("SQL schema job did not complete within the wait limit")


def group_scope(config):
    """今回の配備先となるサービス用リソースグループのIDを返す。"""
    return '/subscriptions/' + config['subscriptionId'] + '/resourceGroups/' + config['resourceGroupNames']['svc']


def wait_for_application(config, transport, *, sleep=time.sleep, monotonic=time.monotonic, timeout=900, progress=print,
                         expected_catalog=None, previous_revision=None, expected_websocket=False):
    target = group_scope(config) + '/providers/Microsoft.App/containerApps/' + resource_names(config)['application']
    environment_id = broker_environment_id(config)
    deadline = monotonic() + timeout
    notice = monotonic() + 60
    while monotonic() < deadline:
        body = checked(transport, 'GET', target + '?api-version=' + APP_API, label='Read broker readiness')
        properties = body.get('properties', {})
        if not uses_broker_environment(properties, environment_id):
            raise ValueError('Credential Broker readiness requires its dedicated environment')
        revision = properties.get('latestRevisionName')
        if revision and revision != previous_revision and properties.get('latestReadyRevisionName') == revision:
            ready = checked(transport, 'GET', target + '/revisions/' + revision + '?api-version=' + APP_API,
                            label='Read broker revision health').get('properties', {})
            if (ready.get('healthState') == 'Healthy' and ready.get('provisioningState') == 'Provisioned'
                    and ready.get('runningState') == 'Running'):
                if expected_catalog is not None:
                    for source in (properties, ready):
                        containers = source.get('template', {}).get('containers', [])
                        if len(containers) != 1 or [row.get('value') for row in containers[0].get('env', [])
                                                    if row.get('name') == BROKER_ENV] != [expected_catalog]:
                            raise ValueError('Broker revision catalog differs from the selected Foundry inventory')
                        preference = [row.get('value') if not row.get('secretRef') else None
                                      for row in containers[0].get('env', []) if row.get('name') == WEBSOCKET_ENV]
                        if preference != (['true'] if expected_websocket else []):
                            raise ValueError('Broker revision WebSocket preference differs from the verified route')
                return
        if properties.get('provisioningState') == 'Failed':
            raise ValueError('Credential broker application failed to provision')
        if monotonic() >= notice:
            progress('認証窓口: 新しいリビジョンの正常起動を待っています。', flush=True)
            notice = monotonic() + 60
        sleep(10)
    raise ValueError('Credential broker revision is not ready; inspect Container Apps before publishing APIs')
