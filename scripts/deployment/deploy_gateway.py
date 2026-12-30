#!/usr/bin/env python3
"""CoreのDBを使うGatewayのCM・SQLジョブ・Broker・APIを順に配備する。"""
from __future__ import annotations

import os
import sys

# CLI自身と子のPythonが公開ソースの横へbytecodeを書かないようにします。
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["AZURE_LOGGING_ENABLE_LOG_FILE"] = "false"

import argparse
import copy
import json
from pathlib import Path
import re
import subprocess
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers.configuration import build_bicep_configuration, load_configuration_source
from deployment.helpers import credential_oidc_identity
from deployment.helpers.paths import REPOSITORY, local_paths
from deployment.helpers.private_permissions import check_private_permissions
from deployment.helpers.foundry_receipt import current_foundry_receipt, missing_foundry_inventory, read_foundry_receipt
from deployment.helpers.foundry_accounts import ai_account_name, LANGUAGE_ACCOUNT_KEY
from deployment.helpers.pii_foundation import receipt_account_name, receipt_database_name, verify_receipt_store
from deployment.helpers.subnet_names import subnet_resource_id
from deployment.helpers.apim_naming import apim_instance_id, apim_name
from deployment.helpers.key_vault_naming import apim_vault_name, application_vault_name
from deployment.helpers.registry_naming import registry_name
from deployment.helpers.credential_image import (
    build_image, checked, read_build_receipt, reusable_image, source_bundle,
)
from deployment.helpers.credential_broker_lifecycle import broker_environment_id, prepare_secret, uses_broker_environment
from deployment.helpers.credential_pools import credential_login_enabled, resource_names, verify_existing_provider_registrations
from deployment.helpers.management_client_assets import management_client_inventory, update_management_client_assets
from deployment.helpers.credential_manager_roles import role_ids, verify_role_definitions
from deployment.helpers.sql_foundation import database_binding, identity_binding, verify_database, verify_identity
from deployment.helpers.sql_migration import run_migration
from deployment.helpers.ingress import configure_named_values, require_shared_ingress
from deployment.lifecycle import ArmTransport, DeploymentError, protected_json, run, state_from_outputs
from catalog.standard_apis import resolve_publication_configuration
from deployment.helpers import responses_catalog
from operations.common import OperationError, lock_environment
from operations.waf_policy import reconcile as configure_data_waf, selected_profiles as data_waf_profiles

# 統合配備はAPIMとCredential Brokerの内部実装を読み込みます。
sys.path[:0] = [str(REPOSITORY / 'apps/api-gateway/deploy'), str(REPOSITORY / 'apps/credential-broker/deploy')]
import api_publication
from broker_deployment import wait_for_application, wait_for_schema
from gateway_ingress import (
    configure_gateway_identity_callback_waf, configure_gateway_speech_waf, speech_content_type_paths,
    configure_gateway_document_waf, document_upload_limit, gateway_audit_backend,
)

APP_API = '2025-01-01'
ARM_API = '2022-09-01'
MODULE = REPOSITORY / 'apps/api-gateway/deploy/main.bicep'


def group_scope(config):
    """今回選んだ環境のサービス用RGを返す。"""
    return f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['svc']}"


def foundation_inputs(config, state):
    """現在のinfraが保存した共通基盤出力だけを参照する。"""
    if (any(state.get(key) != config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem'))
            or state.get('apimInstanceId') != apim_instance_id(config)
            or state.get('capacityProfile') != config.get('capacityProfile')):
        raise ValueError('Infrastructure deployment state differs from the selected configuration')
    output, stem = state['outputs'], config['resourceStem']
    foundation = output.get('gatewayFoundation')
    if not isinstance(foundation, dict) or not foundation:
        raise ValueError('Load the current infrastructure deployment state to get the required gatewayFoundation output')
    require_shared_ingress(config, output)
    foundation = copy.deepcopy(foundation)
    expected = {
        'resourceGroup': config['resourceGroupNames']['svc'],
        'identityResourceGroup': config['resourceGroupNames']['id'],
        'apimName': apim_name(config), 'vaultName': application_vault_name(stem),
        'apimVaultName': apim_vault_name(stem),
        'brokerEnvironmentName': f'cae-{stem}-broker', 'registryName': registry_name(stem),
        'sqlServer': f'sql-{stem}.database.windows.net',
    }
    for name, value in expected.items():
        if foundation.get(name) != value:
            raise ValueError('Foundation output differs from this environment: ' + name)
    pii = foundation.get('piiMasking') or {}
    cosmos_name = receipt_account_name(stem)
    cosmos_host = f'https://{cosmos_name}.documents.azure.com'
    language_endpoint = 'https://' + ai_account_name(stem, LANGUAGE_ACCOUNT_KEY) + '.cognitiveservices.azure.com'
    if (not isinstance(pii, dict) or set(pii) != {'cosmosEndpoint', 'database', 'container', 'languageEndpoint'}
            or pii.get('database') != receipt_database_name(stem) or pii.get('container') != 'receipts'
            or pii.get('cosmosEndpoint') not in (cosmos_host, cosmos_host + '/', cosmos_host + ':443/', cosmos_host + ':443')
            or pii.get('languageEndpoint') != language_endpoint):
        raise ValueError('Update the selected Core foundation and its PII receipt output before deploying the Gateway')
    subnet_id = subnet_resource_id(config, 'broker')
    for name, value in (('brokerEnvironmentId', broker_environment_id(config)), ('brokerSubnetId', subnet_id)):
        if str(foundation.get(name, '')).casefold() != value.casefold():
            raise ValueError('Foundation output differs from this environment: ' + name)
    if not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+\.azurecontainerapps\.io', str(foundation.get('brokerEnvironmentDomain', ''))):
        raise ValueError('The foundation output must record the private Broker environment domain')
    database_binding(config, foundation, 'credentials', server_key='sqlServer')
    for key, purpose in (('schemaIdentity', 'credential-schema'), ('runtimeIdentity', 'credential-broker'),
                         ('reconcileIdentity', 'credential-reconcile')):
        identity_binding(config, foundation.get(key), purpose)
    role_ids(config, foundation)
    management_client_inventory(config, state)
    vault = 'https://' + expected['apimVaultName'] + '.vault.azure.net/secrets/'
    features = output.get('ingressSecrets', {})
    foundation['l7IngressSecretIdentifier'] = vault + 'core-l7-ingress-secret' if features.get('l7IngressEnabled') is True else ''
    foundation['realtimeTicketSecretIdentifier'] = vault + 'core-realtime-ticket-key' if features.get('ownerTicketEnabled', features.get('realtimeEnabled')) else ''
    return foundation


def build_state(state, foundation):
    """既存の共通イメージビルド処理へ、参照するACR情報だけを渡す。"""
    result = copy.deepcopy(state)
    result['outputs']['credentialBroker'] = {**result['outputs'].get('credentialBroker', {}),
        'registryName': foundation['registryName']}
    return result


def verify_foundation(config, foundation, transport):
    """配備先の共通リソースと現在のマネージドIDを読み取る。変更は行わない。"""
    verify_receipt_store(config, transport, require_ready=True)
    service = group_scope(config) + '/providers/'
    apim = checked(transport, 'GET', service + 'Microsoft.ApiManagement/service/' + foundation['apimName']
                   + '?api-version=2024-05-01', label='Read Gateway APIM')
    principal = apim.get('identity', {}).get('principalId')
    if (apim.get('properties', {}).get('virtualNetworkType') != 'Internal'
            or not re.fullmatch(r'[0-9a-fA-F-]{36}', str(principal or ''))):
        raise ValueError('The selected internal APIM and its managed identity must be ready')
    foundation['apimPrincipalId'] = principal
    for key in ('schemaIdentity', 'runtimeIdentity', 'reconcileIdentity'):
        verify_identity(config, foundation[key], transport, checked)
    verify_database(config, foundation['sqlServerId'], foundation['sqlServer'], foundation['databaseId'], transport, checked)
    verify_role_definitions(config, foundation,
        lambda path: checked(transport, 'GET', path, label='Read Core Credential Manager role'))
    environment = checked(transport, 'GET', foundation['brokerEnvironmentId'] + '?api-version=' + APP_API,
                          label='Read Broker Container Apps environment')
    properties = environment.get('properties', {})
    vnet = properties.get('vnetConfiguration') or {}
    if (str(environment.get('id', '')).casefold() != foundation['brokerEnvironmentId'].casefold()
            or properties.get('provisioningState') != 'Succeeded'
            or properties.get('defaultDomain') != foundation['brokerEnvironmentDomain']
            or properties.get('publicNetworkAccess') not in (None, 'Disabled')
            or vnet.get('internal') is not True
            or str(vnet.get('infrastructureSubnetId', '')).casefold() != foundation['brokerSubnetId'].casefold()):
        raise ValueError('The dedicated private Broker environment or its subnet differs from the infrastructure deployment state')
    verify_broker_workload_bindings(config, foundation['brokerEnvironmentId'], transport)


def verify_broker_workload_bindings(config, environment_id, transport):
    """同名の既存アプリとジョブの所属環境を、配備による変更の前に確認します。"""
    names = resource_names(config)
    scope = group_scope(config) + '/providers/Microsoft.App/'
    for kind, name in (('containerApps', names['application']), ('jobs', names['schemaJob']), ('jobs', names['reconcileJob'])):
        target = scope + kind + '/' + name
        response = transport.request('GET', target + '?api-version=' + APP_API)
        if response.get('statusCode') == 404:
            continue
        body = response.get('body') or {}
        if response.get('statusCode') != 200 or str(body.get('id', '')).casefold() != target.casefold():
            raise ValueError('Existing Credential Broker workload could not be verified')
        if not uses_broker_environment(body.get('properties') or {}, environment_id):
            raise ValueError('An existing Credential Broker workload belongs to a different environment; plan its migration before deployment')


def broker_secret(config, foundation, transport):
    """既存の内部共有鍵を保持し、初回だけローカルで生成する。"""
    target = (group_scope(config) + '/providers/Microsoft.KeyVault/vaults/' + foundation['apimVaultName']
              + '/secrets/core-credential-broker-key?api-version=2023-07-01')
    response = transport.request('GET', target)
    if response.get('statusCode') == 200:
        return ''
    if response.get('statusCode') != 404:
        raise ValueError('Credential broker key metadata could not be read')
    return prepare_secret(config, REPOSITORY, protected_json)['credentialBrokerKey']


def run_json(arguments):
    """CLIのJSONを読み取る。失敗時に秘密を含み得る標準出力・エラーは表示しない。"""
    if os.name == 'nt' and arguments[0] == 'az':
        return run(arguments)
    result = subprocess.run(arguments, cwd=REPOSITORY, capture_output=True, text=True, encoding='utf-8', timeout=180)
    if result.returncode:
        raise ValueError('Azure CLI or Bicep operation failed; inspect the selected deployment')
    return json.loads(result.stdout) if result.stdout.strip() else {}


def deploy_resources(config, values, template, transport, *, timeout=1800, sleep=time.sleep, monotonic=time.monotonic, progress=print):
    """差分をIncrementalで反映し、成功した配備の公開出力を返す。"""
    target = group_scope(config) + '/providers/Microsoft.Resources/deployments/' + config['resourceStem'] + '-gateway'
    path = target + '?api-version=' + ARM_API
    checked(transport, 'PUT', path, {'properties': {'mode': 'Incremental', 'template': template,
        'parameters': {key: {'value': value} for key, value in values.items()}}}, label='Deploy application resources')
    deadline, notice = monotonic() + timeout, monotonic() + 45
    while monotonic() < deadline:
        body = checked(transport, 'GET', path, label='Read application deployment')
        properties = body.get('properties', {})
        if properties.get('provisioningState') == 'Succeeded':
            return {key: value['value'] for key, value in properties.get('outputs', {}).items()}
        if properties.get('provisioningState') in ('Failed', 'Canceled'):
            raise ValueError('Gateway resource deployment failed; inspect the selected deployment.')
        if monotonic() >= notice:
            progress('Gateway: Azureリソースへの反映を待っています。', flush=True)
            notice = monotonic() + 45
        sleep(10)
    raise ValueError('Gateway deployment is still pending; inspect the selected deployment.')


def deploy_release(config, state, values, templates, transport, *, deploy=deploy_resources,
                   schema_wait=wait_for_schema, readiness_wait=wait_for_application,
                   refresh=configure_named_values, publish=api_publication.execute_plan,
                   callback_waf=configure_gateway_identity_callback_waf,
                   speech_waf=configure_gateway_speech_waf,
                   document_waf=configure_gateway_document_waf, data_waf=configure_data_waf, progress=print,
                   publication_checkpoint=None, record_stage=None, on_plan=None, client_prepare=update_management_client_assets,
                   sql_migrate=run_migration):
    """SQL成功後だけアプリとAPIを更新する。共有鍵・CM接続・既存SQLデータは維持する。"""
    progress('Gateway: CM と Core DB 用の SQL 初期化ジョブを配備します。', flush=True)
    def prepare_schema():
        initialized = deploy(config, values, templates['gateway'], transport)
        client_prepare(config, state, initialized, transport, component='gateway')

    sql_migrate(config, 'gateway', transport, values.get('foundation', {}).get('schemaIdentity'),
                prepare_schema, schema_wait, image_digest=values['imageDigest'])
    values['brokerKey'] = ''  # 2段階目に同じ鍵の新バージョンを作らない。
    progress('Gateway: ブローカーとAPIM接続設定を反映します。', flush=True)
    values['deployApplication'] = True
    deployed = deploy(config, values, templates['gateway'], transport)
    client_prepare(config, state, deployed, transport, component='gateway')
    readiness_wait(config, transport, expected_catalog=values['responsesCatalog'],
                   **({'expected_websocket': True} if values.get('responsesWebSocketEnabled') else {}))
    current = copy.deepcopy(state)
    current['outputs']['credentialBroker'] = deployed.get('credentialBroker', {})
    refresh(config, current['outputs'], transport)
    progress('Gateway: API・製品・ポリシーを公開します。', flush=True)
    plan = api_publication.prepare_plan(config, current)
    deployment = {'azdUpExecuted': False, 'sqlInitialized': True, 'applicationReady': True,
                  'imageDigest': values['imageDigest'] or None, 'credentialBroker': deployed.get('credentialBroker', {})}
    options = {}
    if publication_checkpoint is not None:
        options['checkpoint'] = publication_checkpoint
    if on_plan is not None:
        options['on_plan'] = on_plan
    if record_stage is not None:
        def save_stage(publication):
            record_stage({'scope': publication_scope(config, plan), 'gatewayDeployment': deployment,
                          'publication': publication})

        options['record_stage'] = save_stage
    publication = publish(config, current, plan, templates['apis'], transport, **options)
    waf = configure_gateway_waf(config, transport, state=current, callback_waf=callback_waf, speech_waf=speech_waf,
                                document_waf=document_waf, data_waf=data_waf, progress=progress)
    return {**deployment, 'status': 'deployed', 'apiPublication': publication, **waf, 'runtimeVerified': False}


def publication_scope(config, plan):
    return {**{key: config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem')},
            'apimId': plan['apimId'], 'deploymentId': plan['deploymentId']}


def configure_gateway_waf(config, transport, *, state, callback_waf=configure_gateway_identity_callback_waf,
                          speech_waf=configure_gateway_speech_waf, document_waf=configure_gateway_document_waf,
                          data_waf=configure_data_waf, progress=print):
    audit_backend = gateway_audit_backend(config, state)
    backend_options = {} if audit_backend is None else {'audit_backend': audit_backend}
    callback = None
    if credential_login_enabled(config):
        progress('Gateway: 本人認証callback用WAFを設定します。', flush=True)
        callback = callback_waf(config, transport, **backend_options)
    speech = None
    if speech_content_type_paths(config):
        progress('Gateway: 音声APIのSSML/WAV用WAFを設定します。', flush=True)
        speech = speech_waf(config, transport, **backend_options)
    document = None
    if document_upload_limit(config) is not None:
        progress('Gateway: 文書解析APIのファイル受付用WAFを設定します。', flush=True)
        document = document_waf(config, transport, **backend_options)
    data = None
    if data_waf_profiles(config, ('gateway',)):
        progress('Gateway: 公開APIの用途ごとにWAF本文検査と除外を設定します。', flush=True)
        data = data_waf(config, transport, scopes=('gateway',))
    return {'callbackWaf': callback, 'speechWaf': speech, 'documentWaf': document, 'dataWaf': data}


def main(argv=None, *, _locked_workspace=None, _responses=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--state-file', type=Path)
    parser.add_argument('--deployment-name', help='Completed infrastructure deployment at subscription scope for CI or a missing local state')
    parser.add_argument('--image-digest', help='Use an existing credential-broker image by immutable sha256 digest')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--allow-empty-responses', action='store_true',
                        help='Responses 対応の配備が 0 件でも Broker に空の一覧を配布する')
    parser.add_argument('--resume-closed-stage', action='store_true',
                        help='Resume the recorded same-scope Gateway API stage after a terminal ARM failure')
    args = parser.parse_args(argv)
    if args.resume_closed_stage and (not args.execute or args.image_digest is not None):
        parser.error('--resume-closed-stage requires --execute and does not rebuild the Broker image')
    source = load_configuration_source(args.config)
    workspace = local_paths(source, REPOSITORY)
    workspace.checked(args.config)
    workspace.check_selection(source)
    if _locked_workspace is not None:
        if not args.execute or _locked_workspace != workspace:
            raise ValueError('The held release lock does not match the selected Gateway environment')
        return run_gateway(args, source, workspace, responses=_responses)
    if args.execute:
        with lock_environment(workspace):
            source = load_configuration_source(args.config)
            workspace.check_selection(source)
            if local_paths(source, REPOSITORY).root != workspace.root:
                raise ValueError('Gateway configuration changed its selected environment before the operation lock')
            return run_gateway(args, source, workspace)
    return run_gateway(args, source, workspace)


def run_gateway(args, source, workspace, *, responses=None):
    args.state_file = workspace.checked(args.state_file or workspace.state / 'latest.json')
    args.output = workspace.checked(args.output or workspace.state / 'gateway-plan.json')
    build_record = workspace.state / 'credential-broker-build.json'
    publication_record = workspace.checked(workspace.state / 'gateway-api-source.json')
    stage_path = workspace.checked(workspace.state / 'gateway-api-closed-stage.json')
    from deployment.helpers.current_foundation import application_state
    from deployment.helpers.apim_generations import assert_current_instance, verify_state
    from deployment.helpers.configuration import normalize_configuration

    config = normalize_configuration(source)
    if args.execute and config.get('publishApis') is not True:
        raise ValueError('Set publishApis=true to deploy the Gateway APIs')
    if args.image_digest is not None and not re.fullmatch(r'sha256:[0-9a-f]{64}', args.image_digest):
        raise ValueError('Use an immutable sha256 image digest')
    current = not args.resume_closed_stage and not args.deployment_name and (args.execute or not args.state_file.exists())
    transport = ArmTransport(config) if current else None
    if current:
        assert_current_instance(config, workspace)
        state = application_state(config, transport, 'gateway')
    elif args.deployment_name:
        # 計画時も、このオプションを使った場合に限り基盤の配備記録を読み取ります。
        from deployment.helpers.configuration import load_configuration
        initial = load_configuration(args.config)
        deployed = run_json(['az', 'deployment', 'sub', 'show', '--name', args.deployment_name,
                             '--subscription', initial['subscriptionId'], '-o', 'json'])
        if deployed.get('properties', {}).get('provisioningState') != 'Succeeded':
            raise ValueError('Select a successfully completed infrastructure deployment')
        state = state_from_outputs(initial, {key: value['value'] for key, value in deployed['properties']['outputs'].items()})
    else:
        state = json.loads(args.state_file.read_text(encoding='utf-8'))
    foundry_receipt = None
    if source.get('apiDefinitions') == []:
        if current:
            foundry_receipt = current_foundry_receipt(config, state, transport)
        else:
            foundry_receipt = read_foundry_receipt(workspace)
            if (not args.execute and not args.deployment_name
                    and missing_foundry_inventory(config, state, foundry_receipt)):
                assert_current_instance(config, workspace)
                verify_state(config, state)
                foundry_receipt = current_foundry_receipt(config, state, ArmTransport(config))
    config = resolve_publication_configuration(source, state, foundry_receipt=foundry_receipt)
    if args.execute and publication_record.is_file():
        # 通常適用では保存先の権限だけを確認し、前回の生成元は中断からの再開時だけ読む。
        check_private_permissions(publication_record)
        if args.resume_closed_stage:
            state['apiPublicationSourceCheckpoint'] = json.loads(publication_record.read_text(encoding='utf-8'))
    foundation = foundation_inputs(config, state)
    publication_plan = (api_publication.prepare_plan(config, state, resume=True) if args.resume_closed_stage
                        else api_publication.prepare_plan(config, state))
    if args.resume_closed_stage:
        check_private_permissions(stage_path)
        stage = json.loads(stage_path.read_text(encoding='utf-8'))
        if (not isinstance(stage, dict) or set(stage) != {'scope', 'gatewayDeployment', 'publication'}
                or stage['scope'] != publication_scope(config, publication_plan)
                or not isinstance(stage['publication'], dict)):
            raise ValueError('The recorded Gateway API stage does not match the selected publication')
        deployment = stage['gatewayDeployment']
        if (not isinstance(deployment, dict) or set(deployment) != {
                'azdUpExecuted', 'sqlInitialized', 'applicationReady', 'imageDigest', 'credentialBroker'}
                or deployment['azdUpExecuted'] is not False or deployment['sqlInitialized'] is not True
                or deployment['applicationReady'] is not True or not isinstance(deployment['credentialBroker'], dict)):
            raise ValueError('The recorded Gateway workload deployment is incomplete')
        transport = ArmTransport(config)
        template = run_json(['az', 'bicep', 'build', '--file', str(api_publication.MODULE), '--stdout'])
        publication = api_publication.execute_plan(config, state, publication_plan, template, transport,
            stage_record=stage['publication'], checkpoint=lambda value: protected_json(publication_record, value))
        waf = configure_gateway_waf(config, transport, state=state)
        result = {**deployment, **waf, 'status': 'deployed', 'publicationResumed': True,
                  'apiPublication': publication, 'runtimeVerified': False}
        protected_json(workspace.state / 'gateway-deployment.json', result)
        return report_deployment(result)
    login_enabled = credential_login_enabled(config)
    data, source_hash = source_bundle() if not args.image_digest else (None, None)
    image_state = build_state(state, foundation)
    transport = ArmTransport(config) if args.execute else None
    digest = args.image_digest or reusable_image(config, image_state, source_hash, build_record, transport=transport)
    values = {'configuration': build_bicep_configuration(config), 'foundation': foundation,
              'imageDigest': digest or '', 'brokerCpu': str(config['credentialBroker']['cpu']), 'deployApplication': False}
    with_catalog = responses_catalog.uses_responses(config)
    if args.execute:
        if with_catalog and responses is None:
            responses = responses_catalog.read_models(config, state, transport,
                                                       allow_empty=args.allow_empty_responses)
        values['responsesCatalog'] = responses_catalog.broker_catalog(responses or [])
        if with_catalog and responses_catalog.prefer_websockets(config, transport):
            values['responsesWebSocketEnabled'] = True
    from deployment.helpers.gateway_obo_identity import deployment_settings as gateway_obo_settings
    graph_obo = gateway_obo_settings(config, state)
    if graph_obo:
        values['graphObo'] = graph_obo
    oidc = credential_oidc_identity.deployment_settings(config, state)
    if oidc:
        values['credentialOidcIdentity'] = oidc
    summary = {'status': 'planned', 'azureWrites': 0, 'azdUpRequired': False,
        'apiSelection': 'specified' if source.get('apiDefinitions') else 'standard',
        'apiCount': len(config['apiDefinitions']), 'credentialBrokerEnabled': True,
        'application': resource_names(config)['application'],
        'database': resource_names(config)['database'],
        'imageBuild': not digest,
        'imageReuseVerificationPending': not args.execute and not args.image_digest,
        'responsesCatalogPending': with_catalog and not args.execute,
        'steps': ['build-or-reuse-image', 'prepare-broker-runtime-bindings', 'initialize-sql',
                  'update-broker-and-apim-settings', 'publish-apis-products', 'reconcile-released-api-membership', 'remove-default-apim-samples']
                 + (['configure-gateway-identity-callback-waf'] if login_enabled else [])
                 + (['configure-gateway-speech-waf'] if speech_content_type_paths(config) else [])
                 + (['configure-gateway-document-waf'] if document_upload_limit(config) is not None else [])
                 + (['configure-gateway-data-waf'] if data_waf_profiles(config, ('gateway',)) else [])}
    protected_json(args.output, {**summary, 'parameters': values, 'sourceSha256': source_hash,
                                  'apiPublication': publication_plan})
    if not args.execute:
        print(json.dumps({**summary, 'plan': str(args.output)}, ensure_ascii=False))
        return 0
    # コンパイルと基盤・フェデレーションの照合を終えてからAzureを変更します。
    templates = {'gateway': run_json(['az', 'bicep', 'build', '--file', str(MODULE), '--stdout']),
                 'apis': run_json(['az', 'bicep', 'build', '--file', str(api_publication.MODULE), '--stdout'])}
    verify_foundation(config, foundation, transport)
    credential_oidc_identity.verify_identity(oidc, transport)
    verify_existing_provider_registrations(config, publication_plan['apimId'], transport)
    if graph_obo:
        identity = checked(transport, 'GET', graph_obo['managedIdentityResourceId'] + '?api-version=2023-01-31',
                           label='Read Graph OBO identity')
        props = identity.get('properties', {})
        if (str(identity.get('id', '')).casefold() != graph_obo['managedIdentityResourceId'].casefold()
                or props.get('tenantId') != graph_obo['tenantId']
                or props.get('clientId') != graph_obo['managedIdentityClientId']
                or props.get('principalId') != graph_obo['managedIdentityPrincipalId']):
            raise ValueError('The Graph OBO identity has changed; verify its federated credential before deployment')
    values['brokerKey'] = broker_secret(config, foundation, transport)
    if not digest:
        values['imageDigest'] = build_image(config, image_state, transport, data=data, source_hash=source_hash,
            record=lambda value: protected_json(build_record, value), prior_receipt=read_build_receipt(build_record))

    def save_changes(changes):
        protected_json(workspace.checked(workspace.state / 'gateway-api-changes.json'), changes)
        print(f"Gateway: APIM の差分は作成 {len(changes['create'])} 件、更新 {len(changes['update'])} 件、"
              f"撤去 {len(changes['delete'])} 件です。", flush=True)

    result = deploy_release(config, state, values, templates, transport, on_plan=save_changes,
                            publication_checkpoint=lambda value: protected_json(publication_record, value),
                            record_stage=lambda value: protected_json(stage_path, value))
    protected_json(workspace.state / 'gateway-deployment.json', result)
    return report_deployment(result)


def report_deployment(result):
    summary = copy.deepcopy(result)
    # Actual source XML is protected output, never CLI stdout or public evidence.
    summary.get('apiPublication', {}).pop('entraPublicationSource', None)
    summary.get('apiPublication', {}).pop('credentialBrowserPublicationSource', None)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, KeyError, TypeError, DeploymentError, OperationError, subprocess.SubprocessError) as error:
        detail = str(error) if isinstance(error, (ValueError, DeploymentError, OperationError)) else 'check the selected configuration and completed infrastructure deployment state'
        raise SystemExit('Gateway deployment stopped: ' + detail) from None
