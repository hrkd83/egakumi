#!/usr/bin/env python3
"""CoreのPortal専用DBに対するSQL初期化とPortalコンテナーを配備する。"""
from __future__ import annotations

import os
import sys

# CLI自身と子のPythonが公開ソースの横へbytecodeを書かないようにします。
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import json
from pathlib import Path
import re
import subprocess
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers.configuration import load_configuration
from deployment.helpers.paths import REPOSITORY, local_paths
from deployment.helpers.apim_naming import apim_instance_id, apim_name
from deployment.helpers.key_vault_naming import application_vault_name
from deployment.helpers.registry_naming import registry_name
from deployment.helpers.portal_authentication import prepare_secret
from deployment.helpers.portal_resources import resource_names
from deployment.helpers.portal_image import source_bundle, build_image, reusable_image, read_build_receipt, model_catalog_availability
from deployment.helpers.foundry_accounts import published_foundry_models
from deployment.helpers import responses_catalog
from deployment.helpers.foundry_receipt import (
    current_foundry_receipt, missing_foundry_inventory, publication_inventory, read_foundry_receipt,
)
from deployment.helpers.portal_gateway import configure_portal_callback_waf, require_appgw_backend_tls_ready
from deployment.helpers.public_health_http import read_public_json
from deployment.helpers.management_client_assets import management_client_inventory, update_management_client_assets
from deployment.helpers.sql_foundation import database_binding, identity_binding, verify_database, verify_identity
from deployment.helpers.sql_migration import run_migration
from deployment.helpers.credential_image import checked
from deployment.helpers.subnet_names import subnet_resource_id
from deployment.helpers.tags import resource_tags
from deployment.lifecycle import ArmTransport, DeploymentError, protected_json, run, state_from_outputs
from operations.common import OperationError, lock_environment
from operations.waf_policy import reconcile as configure_data_waf

APP_API = '2025-01-01'
ARM_API = '2022-09-01'
NETWORK_API = '2024-05-01'


def run_json(arguments):
    """標準出力のJSONだけを読み、資格情報を含み得る失敗出力は表示しない。"""
    if os.name == 'nt' and arguments[0] == 'az':
        return run(arguments)
    result = subprocess.run(arguments, capture_output=True, text=True, encoding='utf-8', timeout=180)
    if result.returncode:
        raise ValueError('Azure CLI or Bicep operation failed; inspect the selected command')
    return json.loads(result.stdout) if result.stdout.strip() else {}


def group_scope(config):
    return f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['svc']}"


def deployment_inputs(config, state, image_digest=None, *, workspace=None, foundry_receipt=None):
    """現在のinfraが保存した基盤出力から、今回の環境だけを参照する。"""
    if image_digest is not None and not re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest):
        raise ValueError('Use an immutable sha256 image digest')
    if (any(state.get(key) != config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem'))
            or state.get('apimInstanceId') != apim_instance_id(config)
            or state.get('capacityProfile') != config.get('capacityProfile')):
        raise ValueError('Infrastructure deployment state differs from the selected configuration')
    stem = config['resourceStem']
    outputs = state.get('outputs', {})
    if not isinstance(outputs, dict):
        raise ValueError('Current infrastructure deployment outputs are required')
    if outputs.get('names', {}).get('apim') != apim_name(config):
        raise ValueError('The provisioned APIM name differs from the selected construction instance')
    gateway = outputs.get('gateway')
    if (not isinstance(gateway, dict)
            or not isinstance(gateway.get('publicUrl'), str) or not gateway['publicUrl']):
        raise ValueError('The current Gateway public URL output is required')
    # load_configurationで検証済みの公開ホストと正式出力を厳密に照合します。
    # 別ホストやポート・パス等を持つURLを補完・正規化して配備を続けません。
    gateway_origin = 'https://' + config['gateway']['publicHostName']
    if gateway['publicUrl'] != gateway_origin:
        raise ValueError('The provisioned Gateway public URL differs from the selected configuration')
    portal = outputs.get('portal', {})
    svc = group_scope(config) + '/providers/'
    identities = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['id']}/providers/Microsoft.ManagedIdentity/userAssignedIdentities/"
    expected = {
        'applicationName': f'ca-{stem}-portal', 'environmentName': f'cae-{stem}',
        'registryName': registry_name(stem),
    }
    for key, value in expected.items():
        if portal.get(key) != value:
            raise ValueError('Portal foundation output differs from the selected environment: ' + key)
    if str(portal.get('applicationId', '')).lower() != (svc + 'Microsoft.App/containerApps/' + expected['applicationName']).lower():
        raise ValueError('Portal application scope differs from the selected service group')
    runtime = identity_binding(config, portal.get('runtimeIdentity'), 'portal-pull')
    schema = identity_binding(config, portal.get('schemaIdentity'), 'portal-schema')
    sql_server_id, database_name, database_id = database_binding(config, portal, 'portal', server_key='sharedSqlServer')
    management_client_inventory(config, state)
    authentication = config['portal'].get('authentication', {})
    tenant_id = config['tenantId']
    if not authentication.get('clientId'):
        raise ValueError('Complete the dedicated Portal Entra registration in the foundation tenant before deploying')
    auth_identity = portal.get('authIdentity')
    if not isinstance(auth_identity, dict) or str(auth_identity.get('id', '')).lower() != (identities + f'id-{stem}-portal-auth').lower():
        raise ValueError('The dedicated authentication identity is missing from the initial foundation')
    from deployment.helpers.portal_api_auth import deployment_settings as api_authentication_settings
    api_authentication = api_authentication_settings(config, portal, identities)
    return {
        'stem': stem, 'location': config['location'],
        'tags': resource_tags(config, 'svc'),
        'environmentName': expected['environmentName'], 'registryName': expected['registryName'],
        'runtimeIdentity': runtime, 'schemaIdentity': schema, 'sqlServer': portal['sharedSqlServer'],
        'sqlServerId': sql_server_id, 'databaseName': database_name, 'databaseResourceId': database_id,
        'vaultName': application_vault_name(stem),
        'clientId': authentication['clientId'], 'tenantId': tenant_id,
        'authIdentity': auth_identity,
        'apiAuthentication': api_authentication,
        'modelAvailability': model_catalog_availability(
            published_foundry_models(config, publication_inventory(config, state, foundry_receipt))),
        'publicOrigin': 'https://' + config['portal']['publicHostName'],
        # 基盤の配備出力との一致を確認した公開ドメインを使い、共通購読キーは配備しません。
        'gatewayOrigin': gateway_origin,
        'gatewayKeyHeader': config['gateway']['authentication'].get('subscriptionKeyHeader', 'api-key'),
        'networkResourceGroup': config['resourceGroupNames']['nw'],
        'portalPrefix': config['network']['subnetPrefixes']['portal'],
        'expectedEgressIp': portal.get('expectedEgressIp', ''),
        'imageDigest': image_digest, 'deployApplication': False,
    }


def verify_foundation(config, values, transport):
    """今回使う共通リソースだけを読み、現在のマネージドID情報を取得する。"""
    for key in ('runtimeIdentity', 'schemaIdentity'):
        verify_identity(config, values[key], transport, checked)
    identity = values['authIdentity']
    body = checked(transport, 'GET', identity['id'] + '?api-version=2023-01-31', label='Read Portal authentication identity')
    properties = body.get('properties', {})
    if (str(body.get('id', '')).casefold() != identity['id'].casefold()
            or properties.get('tenantId') != values['tenantId']
            or any(properties.get(field) != identity.get(field) for field in ('clientId', 'principalId'))):
        raise ValueError('The Portal authentication identity has changed; verify its federated credential before deployment')
    if values.get('apiAuthentication'):
        identity = values['apiAuthentication']['identity']
        expected_id = identity['id']
        current = checked(transport, 'GET', expected_id + '?api-version=2023-01-31',
                          label='Read Portal API storage identity')
        properties = current.get('properties', {})
        if (str(current.get('id', '')).casefold() != expected_id.casefold()
                or any(not re.fullmatch(r'[0-9a-fA-F-]{36}', str(identity.get(key) or ''))
                       or str(properties.get(key, '')).casefold() != identity[key].casefold()
                       for key in ('clientId', 'principalId'))):
            raise ValueError('Portal API storage identity differs from the selected foundation')
    prefix = group_scope(config) + '/providers/'
    verify_database(config, values['sqlServerId'], values['sqlServer'], values['databaseResourceId'], transport, checked)
    environment_id = prefix + 'Microsoft.App/managedEnvironments/' + values['environmentName']
    environment = checked(transport, 'GET', environment_id + '?api-version=' + APP_API,
                          label='Read existing Container Apps environment')
    environment_properties = environment.get('properties') or {}
    vnet = environment_properties.get('vnetConfiguration') or {}
    if (environment_properties.get('provisioningState') != 'Succeeded'
            or vnet.get('internal') is not True):
        raise ValueError('The existing private Container Apps environment is not ready')
    subnet_id = subnet_resource_id(config, 'portal')
    if (str(environment.get('id', '')).casefold() != environment_id.casefold()
            or str(vnet.get('infrastructureSubnetId', '')).casefold() != subnet_id.casefold()):
        raise ValueError('The private Portal environment does not match the selected Portal subnet')
    subnet = checked(transport, 'GET', subnet_id + '?api-version=' + NETWORK_API,
                     allowed=(200,), label='Read Portal subnet')
    properties = subnet.get('properties') or {}
    prefixes = properties.get('addressPrefixes') or [properties.get('addressPrefix')]
    if str(subnet.get('id', '')).casefold() != subnet_id.casefold() or prefixes != [values['portalPrefix']]:
        raise ValueError('The live Portal subnet does not match the configured Firewall source CIDR')


def signing_secret(config, values, transport, root=REPOSITORY):
    """既存Key Vault値は更新しない。初回に限り署名鍵を生成して保護保存する。"""
    target = group_scope(config) + '/providers/Microsoft.KeyVault/vaults/' + values['vaultName'] + '/secrets/core-portal-auth-secret'
    response = transport.request('GET', target + '?api-version=2023-07-01')
    if response.get('statusCode') == 200:
        return ''
    if response.get('statusCode') != 404:
        raise ValueError('Portal signing secret metadata could not be read')
    return prepare_secret(config, root, protected_json)['portalAuthenticationSecret']


def error_codes(error):
    """ARM診断はコードだけを返し、要求値を含むメッセージは返さない。"""
    if not isinstance(error, dict):
        return []
    values = [error['code']] if re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', str(error.get('code', ''))) else []
    for child in error.get('details', [])[:5]:
        values.extend(error_codes(child))
    return list(dict.fromkeys(values))[:10]


def deploy_template(config, values, template, transport, *, timeout=1800, sleep=time.sleep, monotonic=time.monotonic, progress=print):
    target = group_scope(config) + '/providers/Microsoft.Resources/deployments/' + config['resourceStem'] + '-portal'
    path = target + '?api-version=' + ARM_API
    checked(transport, 'PUT', path, {'properties': {'mode': 'Incremental', 'template': template,
        'parameters': {key: {'value': value} for key, value in values.items()}}}, label='Deploy Portal resources')
    deadline, notice = monotonic() + timeout, monotonic() + 45
    while monotonic() < deadline:
        body = checked(transport, 'GET', path, label='Read Portal deployment')
        properties = body.get('properties', {})
        status = properties.get('provisioningState')
        if status == 'Succeeded':
            return {key: value['value'] for key, value in properties.get('outputs', {}).items()}
        if status in ('Failed', 'Canceled'):
            raise ValueError('Portal resource deployment failed: ' + ', '.join(error_codes(properties.get('error', {}))) + '; inspect ' + target)
        if monotonic() >= notice:
            progress('ポータル: Azureリソースへの反映を待っています。', flush=True)
            notice = monotonic() + 45
        sleep(10)
    raise ValueError('Portal deployment is still pending; inspect ' + target)


def wait_schema(config, execution, transport, *, timeout=900, sleep=time.sleep, monotonic=time.monotonic, progress=print):
    if not re.fullmatch(r'[A-Za-z0-9-]+', str(execution or '')):
        raise ValueError('Portal SQL execution was not identified')
    target = group_scope(config) + '/providers/Microsoft.App/jobs/' + resource_names(config)['schemaJob'] + '/executions/' + execution
    deadline, notice = monotonic() + timeout, monotonic() + 45
    while monotonic() < deadline:
        body = checked(transport, 'GET', target + '?api-version=' + APP_API, allowed=(200, 404), label='Read Portal SQL initialization')
        status = body.get('properties', {}).get('status')
        if status == 'Succeeded':
            return
        if status in ('Failed', 'Stopped', 'Degraded'):
            raise ValueError('Portal SQL initialization failed; the application was not updated')
        if monotonic() >= notice:
            progress('ポータル: SQL初期化の完了を待っています。', flush=True)
            notice = monotonic() + 45
        sleep(10)
    raise ValueError('Portal SQL initialization is still pending; inspect its job execution')


def wait_application(config, transport, *, expected_image_digest=None, expected_model_availability=None,
                     timeout=900, sleep=time.sleep, monotonic=time.monotonic, progress=print):
    """期待イメージとモデル一覧が反映された正常なリビジョンまで待つ。"""
    if expected_image_digest is not None and not re.fullmatch(r'sha256:[0-9a-f]{64}', expected_image_digest):
        raise ValueError('Portal application readiness requires an immutable image digest')
    expected_image = (f"{registry_name(config['resourceStem'])}.azurecr.io/portal@{expected_image_digest}"
                      if expected_image_digest is not None else None)
    app_name = 'ca-' + config['resourceStem'] + '-portal'
    target = group_scope(config) + '/providers/Microsoft.App/containerApps/' + app_name

    def expected_container(containers):
        if len(containers) != 1 or containers[0].get('name') != 'portal':
            return False
        container = containers[0]
        if expected_image is not None and container.get('image') != expected_image:
            return False
        if expected_model_availability is None:
            return True
        availability = [entry.get('value') for entry in container.get('env', [])
                        if entry.get('name') == 'PORTAL_MODEL_AVAILABILITY']
        return availability == [expected_model_availability]

    verify_template = expected_image is not None or expected_model_availability is not None

    deadline, notice = monotonic() + timeout, monotonic() + 45
    while monotonic() < deadline:
        app = checked(transport, 'GET', target + '?api-version=' + APP_API, label='Read Portal application')
        properties = app.get('properties', {})
        revision = properties.get('latestRevisionName')
        ingress = properties.get('configuration', {}).get('ingress', {})
        containers = properties.get('template', {}).get('containers', [])
        expected_app = not verify_template or expected_container(containers)
        if expected_image is not None:
            expected_app = (expected_app and ingress.get('external') is True
                            and ingress.get('allowInsecure', False) is False and ingress.get('targetPort') == 3000)
        if (properties.get('provisioningState') == 'Succeeded' and expected_app
                and isinstance(revision, str) and re.fullmatch(r'[a-z0-9-]+', revision)
                and revision == properties.get('latestReadyRevisionName')):
            ready = checked(transport, 'GET', target + '/revisions/' + revision + '?api-version=' + APP_API, label='Read Portal revision').get('properties', {})
            containers = ready.get('template', {}).get('containers', [])
            expected_revision = not verify_template or expected_container(containers)
            if (ready.get('healthState') == 'Healthy' and ready.get('provisioningState') == 'Provisioned'
                    and ready.get('runningState') == 'Running' and expected_revision):
                return {'revision': revision, 'expectedImageVerified': expected_image is not None}
        if properties.get('provisioningState') == 'Failed':
            raise ValueError('Portal application failed to provision')
        if monotonic() >= notice:
            progress('ポータル: 新しいリビジョンの起動を待っています。', flush=True)
            notice = monotonic() + 45
        sleep(10)
    raise ValueError('Portal revision is not ready; inspect Container Apps')


def verify_public(origin, *, api_authentication=False, timeout=180, sleep=time.sleep, monotonic=time.monotonic):
    """公開HTTPSのJSONとキャッシュ制御から、指定した機能の準備を照合する。"""
    path = '/api/health/api-auth' if api_authentication else '/api/health'
    expected = {'status': 'ready'} if api_authentication else {'status': 'ok', 'service': 'egakumi-portal'}
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            status, body, cache_control = read_public_json(origin + path,
                accept='application/json', user_agent='egakumi-portal-deployment/1.0', timeout=20)
            if (type(status) is int and status == 200 and type(body) is dict
                    and body == expected
                    and isinstance(cache_control, str) and 'no-store' in cache_control.lower()):
                return
        except (OSError, ValueError):
            pass
        sleep(5)
    if api_authentication:
        raise ValueError('Portal is available, but API authentication storage did not pass its public health check')
    raise ValueError('Portal revision is running but the public health check did not succeed')


def deploy_release(config, values, template, transport, *, state=None,
                   client_prepare=update_management_client_assets, sql_migrate=run_migration):
    """SQLの準備が成功した場合だけ、新しいアプリを公開して疎通確認する。"""
    print('ポータル: 実行権限と Core DB 用の SQL 初期化ジョブを配備します。', flush=True)
    def prepare_schema():
        initialized = deploy_template(config, values, template, transport)
        client_prepare(config, state, initialized, transport, component='portal')

    sql_migrate(config, 'portal', transport, values['schemaIdentity'], prepare_schema, wait_schema,
                image_digest=values['imageDigest'])
    # 初回の署名鍵は作成済み。2段階目は同じ値の新規バージョンも作成しません。
    values['signingSecret'] = ''
    print('ポータル: Microsoft認証の戻り先用WAF設定を確認します。', flush=True)
    callback_waf = configure_portal_callback_waf(config, transport)
    print('ポータル: APIのデータ欄だけへ実測済みWAF除外を設定します。', flush=True)
    data_waf = configure_data_waf(config, transport, scopes=('portal',))
    print('ポータル: SQL初期化が完了しました。アプリを更新します。', flush=True)
    values['deployApplication'] = True
    deployed = deploy_template(config, values, template, transport)
    client_prepare(config, state, deployed, transport, component='portal')
    wait_application(config, transport, expected_image_digest=values['imageDigest'],
                     expected_model_availability=values['modelAvailability'])
    gateway_readiness = require_appgw_backend_tls_ready(config, transport)
    print('ポータル: 公開URLから起動状態を確認します。', flush=True)
    verify_public(values['publicOrigin'])
    if values.get('apiAuthentication', {}).get('scope'):
        verify_public(values['publicOrigin'], api_authentication=True)
    return {'backendTls': gateway_readiness, 'callbackWaf': callback_waf, 'dataWaf': data_waf}


def main(argv=None, *, _locked_workspace=None, _responses=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--state-file', type=Path)
    parser.add_argument('--deployment-name', help='Completed infrastructure deployment at subscription scope, when using CI or no local state file')
    parser.add_argument('--image-digest', help='Use an already registered portal image instead of building it')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--allow-empty-responses', action='store_true',
                        help='Responses 対応の配備が 0 件でも Portal に空の一覧を配布する')
    args = parser.parse_args(argv)
    config = load_configuration(args.config)
    workspace = local_paths(config, REPOSITORY)
    workspace.checked(Path(args.config))
    workspace.check_selection(config)
    if _locked_workspace is not None:
        if not args.execute or _locked_workspace != workspace:
            raise ValueError('The held release lock does not match the selected Portal environment')
        return run_portal(args, config, workspace, responses=_responses)
    if args.execute:
        with lock_environment(workspace):
            config = load_configuration(args.config)
            workspace.check_selection(config)
            if local_paths(config, REPOSITORY).root != workspace.root:
                raise ValueError('Portal configuration changed its selected environment before the operation lock')
            return run_portal(args, config, workspace)
    return run_portal(args, config, workspace)


def run_portal(args, config, workspace, *, responses=None):
    args.state_file = workspace.checked(args.state_file or workspace.state / 'latest.json')
    from deployment.helpers.current_foundation import application_state
    from deployment.helpers.apim_generations import assert_current_instance, verify_state

    current = not args.deployment_name and (args.execute or not args.state_file.exists())
    transport = ArmTransport(config) if current or args.execute else None
    if current:
        assert_current_instance(config, workspace)
        state = application_state(config, transport, 'portal')
    elif args.deployment_name:
        result = run_json(['az', 'deployment', 'sub', 'show', '--name', args.deployment_name,
            '--subscription', config['subscriptionId'], '-o', 'json'])
        if result.get('properties', {}).get('provisioningState') != 'Succeeded':
            raise ValueError('Select a successfully completed infrastructure deployment')
        state = state_from_outputs(config,
            {key: value['value'] for key, value in result.get('properties', {}).get('outputs', {}).items()})
    else:
        state = json.loads(Path(args.state_file).read_text(encoding='utf-8'))
    if current:
        foundry_receipt = current_foundry_receipt(config, state, transport)
    else:
        foundry_receipt = read_foundry_receipt(workspace)
        if not args.deployment_name and missing_foundry_inventory(config, state, foundry_receipt):
            assert_current_instance(config, workspace)
            verify_state(config, state)
            foundry_receipt = current_foundry_receipt(config, state, ArmTransport(config))
    values = deployment_inputs(config, state, args.image_digest, workspace=workspace,
                               foundry_receipt=foundry_receipt)
    data, source_hash = (None, None) if args.image_digest else source_bundle()
    build_record = workspace.state / 'portal-build.json'
    with_catalog = responses_catalog.uses_responses(config)
    if args.execute:
        require_appgw_backend_tls_ready(config, transport)
        if with_catalog:
            if responses is None:
                responses = responses_catalog.read_models(config, state, transport,
                                                           allow_empty=args.allow_empty_responses)
            values['modelAvailability'] = responses_catalog.portal_catalog(values['modelAvailability'], responses)
    if not args.image_digest:
        values['imageDigest'] = reusable_image(config, state, source_hash, build_record,
                                               transport=transport if args.execute else None)
    plan = {'status': 'planned', 'azureWrites': 0, 'azdUpRequired': False,
        'application': 'ca-' + config['resourceStem'] + '-portal', 'database': 'sqldb-' + config['resourceStem'] + '-portal',
        'imageBuild': values['imageDigest'] is None,
        'apiAuthenticationEnabled': bool(values['apiAuthentication'].get('scope')),
        'imageReuseVerificationPending': not args.execute and not args.image_digest,
        'responsesCatalogPending': with_catalog and not args.execute,
        'steps': ['verify-core-database', 'verify-gateway-backend-tls', 'verify-portal-subnet', 'build-and-push-image', 'prepare-runtime-permissions', 'initialize-sql', 'configure-portal-auth-callback-waf', 'update-application', 'verify-expected-image-catalog-and-https-ingress', 'verify-public-health']}
    protected_json(workspace.state / 'portal-plan.json', {**plan, 'parameters': values, 'sourceSha256': source_hash})
    if not args.execute:
        print(json.dumps(plan, ensure_ascii=False))
        return 0
    template = run_json(['az', 'bicep', 'build', '--file', str(REPOSITORY / 'apps/portal/deploy/main.bicep'), '--stdout'])
    verify_foundation(config, values, transport)
    if values.get('apiAuthentication'):
        from deployment.helpers.portal_api_auth import ensure_initial_key
        try:
            values['apiAuthentication']['keyUrl'] = ensure_initial_key(config, workspace, transport, protected_json)
        except OperationError as error:
            raise ValueError(str(error)) from None
    if values['imageDigest'] is None:
        values['imageDigest'] = build_image(config, state, transport, data=data, source_hash=source_hash,
            record=lambda value: protected_json(build_record, value), prior_receipt=read_build_receipt(build_record))
    values['signingSecret'] = signing_secret(config, values, transport)
    gateway_readiness = deploy_release(config, values, template, transport, state=state)
    result = {'status': 'deployed', 'database': plan['database'], 'application': plan['application'],
        'authentication': 'federatedIdentity',
        'sqlInitialized': True, 'applicationReady': True, 'publicHealthVerified': True,
        'apiAuthenticationHealthVerified': bool(values.get('apiAuthentication', {}).get('scope')),
        'imageDigest': values['imageDigest'], 'publicUrl': values['publicOrigin'], 'azdUpExecuted': False,
        'callbackWaf': gateway_readiness['callbackWaf'],
        'backendTls': gateway_readiness['backendTls'],
        'dataWaf': gateway_readiness['dataWaf']}
    protected_json(workspace.state / 'portal-deployment.json', result)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, KeyError, DeploymentError, OperationError, subprocess.SubprocessError) as error:
        detail = str(error) if isinstance(error, (ValueError, DeploymentError, OperationError)) else 'check the selected configuration and completed infrastructure deployment state'
        raise SystemExit('Portal deployment stopped: ' + detail) from None
