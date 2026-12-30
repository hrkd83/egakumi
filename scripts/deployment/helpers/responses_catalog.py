"""Responses の接続先から、Portal と Broker に渡す実配備の一覧を作る。"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from .foundry_accounts import LANGUAGE_ACCOUNT_KEY, ai_account_ids


ARM_VERSION = '2025-06-01'
BROKER_ENV = 'FOUNDRY_RESPONSES_CATALOG'
WEBSOCKET_ENV = 'RESPONSES_WEBSOCKET_ENABLED'
PORTAL_ENV = 'PORTAL_MODEL_AVAILABILITY'
API_NAME = 'openai-inference-v1'
OPERATION = 'responses-create'
_NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}')
_GPT = re.compile(r'gpt-(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([a-z0-9]+)(?:[-_.].*)?)?')
_VARIANT_ORDER = {'astra': 0, 'sol': 1, 'terra': 2, 'luna': 3}


def _catalog_order(row):
    """配備名が別名でも基底モデルの世代と種類で並べ、同順位は配備名で決める。"""
    name = row['name'].casefold()
    model = row['model'].casefold()
    if model == 'model-router' or name == 'model-router':
        return (0, name != 'model-router', name)
    match = _GPT.fullmatch(model)
    if not match:
        return (2, name)
    major, minor, patch, variant = match.groups()
    # 6.10 は 6.9 より新しく、6 は 6.0 と同じ世代。
    return (1, -int(major), -int(minor or 0), -int(patch or 0),
            _VARIANT_ORDER.get(variant, len(_VARIANT_ORDER)), name)


def _get(transport, path):
    response = transport.request('GET', path)
    if (not isinstance(response, dict) or response.get('statusCode') != 200
            or not isinstance(response.get('body'), dict)):
        raise ValueError('Unable to read the Responses deployment inventory')
    return response['body']


def _same_id(value, expected):
    return isinstance(value, str) and value.casefold() == expected.casefold()


def _page_key(path, resource):
    """ARM の同一アカウント、同一一覧、同じ API 版への継続だけを認める。"""
    if not isinstance(path, str) or any(ord(c) <= 32 for c in path):
        raise ValueError('Invalid deployment inventory continuation')
    url = urlsplit(path)
    if (not (path.startswith('/') and not url.netloc
             or url.scheme == 'https' and url.netloc.lower() == 'management.azure.com')
            or url.fragment or url.path.casefold() != resource.casefold()
            or parse_qs(url.query, keep_blank_values=True).get('api-version') != [ARM_VERSION]):
        raise ValueError('Unexpected deployment inventory continuation')
    return url.query


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 160 and value.strip() == value and value.isprintable()


def _candidate(properties):
    if not isinstance(properties, dict) or not _text(properties.get('provisioningState')):
        raise ValueError('Missing Foundry deployment state')
    if properties['provisioningState'] != 'Succeeded':
        return False
    features = properties.get('capabilities', {})
    if not isinstance(features, dict):
        raise ValueError('Invalid Foundry deployment capabilities')
    flag = features.get('responses', False)
    if isinstance(flag, bool):
        return flag
    if isinstance(flag, str) and flag.casefold() in ('true', 'false'):
        return flag.casefold() == 'true'
    raise ValueError('Invalid Foundry Responses capability')


def uses_responses(config):
    """標準公開または標準の Responses 経路を含む個別公開だけを対象にする。"""
    apis = config.get('apiDefinitions', [])
    if not apis:
        return True
    for api in apis:
        if api['name'] != API_NAME:
            continue
        for operation in api['operations']:
            if operation['name'] == OPERATION:
                if (api.get('foundry', LANGUAGE_ACCOUNT_KEY) != LANGUAGE_ACCOUNT_KEY
                        or 'backendOverride' in operation or api.get('backendService') != 'foundryOpenAi'
                        or api.get('path') != 'models/openai/v1' or operation.get('urlTemplate') != '/responses'):
                    raise ValueError('The Responses catalog requires its standard Foundry target')
                return True
    return False


def read_models(config, state, transport, *, allow_empty=False):
    """構築台帳にない手動配備も対象。応答にない出力上限や推論設定は補わない。"""
    account = ai_account_ids(config)[LANGUAGE_ACCOUNT_KEY]
    if not _same_id(state['serviceResourceIds'].get(LANGUAGE_ACCOUNT_KEY), account):
        raise ValueError('The Responses account differs from the selected foundation')
    service = _get(transport, account + '?api-version=' + ARM_VERSION)
    tags = service.get('tags')
    if (not _same_id(service.get('id'), account) or not isinstance(tags, dict)
            or tags.get('azd-product') != config['productName']
            or tags.get('azd-env-name') != config['environmentName']):
        raise ValueError('The Responses account ownership could not be verified')
    resource = account + '/deployments'
    path = resource + '?api-version=' + ARM_VERSION
    pages, names, models = set(), set(), []
    while path is not None:
        key = _page_key(path, resource)
        if key in pages:
            raise ValueError('Repeated deployment inventory page')
        pages.add(key)
        page = _get(transport, path)
        if not isinstance(page.get('value'), list):
            raise ValueError('Missing Foundry deployment list')
        for item in page['value']:
            name = item.get('name') if isinstance(item, dict) else None
            if (not isinstance(name, str) or not _NAME.fullmatch(name) or name.casefold() in names
                    or not _same_id(item.get('id'), resource + '/' + name)):
                raise ValueError('Invalid or duplicate Foundry deployment identity')
            names.add(name.casefold())
            props = item.get('properties')
            if not _candidate(props):
                continue
            model = props.get('model')
            if (not isinstance(model, dict) or not all(_text(model.get(k)) for k in ('name', 'version'))
                    or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', model['name'])):
                raise ValueError('Incomplete Responses deployment metadata')
            row = {'name': name, 'model': model['name'], 'version': model['version']}
            # 高速モードの判定には配備の SKU とアカウントの場所が必要。欠落時も標準の候補は残す。
            sku, location = item.get('sku'), service.get('location')
            if (model.get('format') == 'OpenAI' and isinstance(sku, dict)
                    and _text(sku.get('name')) and _text(location)):
                row.update(sku=sku['name'], location=location)
            models.append(row)
        path = page.get('nextLink')
    if not models and not allow_empty:
        raise ValueError('No Responses deployments found. Verify the source before clearing the catalog')
    return sorted(models, key=_catalog_order)


def resolve_websocket_configuration(config, transport, config_path):
    """基盤の空配列を、選択した入力と現在の Foundry から Gateway 公開時と同じ定義に展開する。"""
    if config.get('publishApis') is not True:
        raise ValueError('Responses WebSocket requires API publication')
    if config.get('apiDefinitions'):
        return config
    if config.get('apiDefinitions') != [] or config_path is None:
        raise ValueError('Resolve the selected API definitions before enabling Responses WebSocket')
    from .configuration import load_configuration_source
    from .current_foundation import base_state

    return resolve_websocket_source(config, transport, load_configuration_source(config_path), base_state(config))


def resolve_websocket_source(config, transport, source, state):
    """認証情報を含む公開用の入力と今回取得した基盤を使う。過去の配備台帳には依存しない。"""
    if config.get('publishApis') is not True or source.get('publishApis') is not True:
        raise ValueError('Responses WebSocket requires API publication')
    if config.get('apiDefinitions'):
        return config
    if config.get('apiDefinitions') != [] or source.get('apiDefinitions') != []:
        raise ValueError('The API selection changed during Responses WebSocket verification')
    from catalog.standard_apis import resolve_publication_configuration
    from .apim_naming import apim_instance_id
    from .current_foundation import public_gateway
    from .foundry_receipt import current_foundry_receipt

    public_gateway(config, transport)
    outputs = state['outputs']
    endpoints = {**outputs['endpoints'], 'public': 'https://' + config['gateway']['publicHostName']}
    state = {**state, 'outputs': {**outputs, 'endpoints': endpoints}}
    receipt = current_foundry_receipt(config, state, transport)
    selected = resolve_publication_configuration(source, state, foundry_receipt=receipt)
    if (selected.get('publishApis') is not True or apim_instance_id(selected) != apim_instance_id(config)
            or any(selected['gateway'].get(key) != config['gateway'].get(key)
                   for key in ('piiRelayEnabled', 'responsesWebSocketEnabled'))):
        raise ValueError('The selected Gateway changed during Responses WebSocket verification')
    return selected


def audit_socket_ready(config, transport):
    """開通前とカタログ同期時に、同じ監査中継の稼働版と転送設定を照合する。"""
    from .apim_naming import apim_name
    from .current_foundation import _owned, _prefix

    stem = config['resourceStem']
    prefix = _prefix(config, 'svc') + 'Microsoft.App/'
    name = f'ca-{stem}-audit'
    relay = _owned(config, transport, prefix + 'containerApps/' + name, '2025-07-01', 'svc')
    props = relay['properties']
    environments = [props[k] for k in ('environmentId', 'managedEnvironmentId') if props.get(k)]
    expected = prefix + f'managedEnvironments/cae-{stem}-audit'
    if (relay.get('name') != name or not environments
            or any(str(value).casefold() != expected.casefold() for value in environments)
            or props.get('configuration', {}).get('activeRevisionsMode') != 'Single'
            or props.get('runningStatus') != 'Running' or not props.get('latestRevisionName')
            or props['latestRevisionName'] != props.get('latestReadyRevisionName')):
        return False
    container, = props['template']['containers']
    env = container['env']
    def values(key):
        return [row.get('value') if not row.get('secretRef') else None for row in env if row['name'] == key]
    return (container.get('name') == 'relay' and values(WEBSOCKET_ENV) == ['true']
            and values('APIM_GATEWAY_HOST') == [apim_name(config) + '.azure-api.net'])


def prefer_websockets(config, transport, *, config_path=None):
    """認証・利用制限を含む経路全体が揃うまで、Broker では HTTP/SSE を案内する。"""
    gateway = config.get('gateway', {})
    if gateway.get('responsesWebSocketEnabled') is not True or gateway.get('piiRelayEnabled') is not True:
        return False
    from ..arm_response import DeploymentError
    from .pii_platform import verify_pii_platform
    from .pii_routing import verify_routing

    try:
        config = resolve_websocket_configuration(config, transport, config_path)
        if not config.get('apiDefinitions') or not uses_responses(config):
            return False
        platform = verify_pii_platform(config, transport)
        verify_routing(config, transport, platform, provision_socket=True, after=True)
        return audit_socket_ready(config, transport)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, DeploymentError):
        # 依存先がまだない場合も REST/SSE の一覧は維持する。未確認の経路は広告しない。
        return False


def broker_catalog(models):
    return json.dumps({'schemaVersion': 1, 'models': models}, separators=(',', ':'))


def portal_catalog(availability, models):
    """Responses だけを入れ替え、他の操作の設定は維持する。"""
    value = json.loads(availability)
    api = value['apis'][API_NAME]
    if value['schemaVersion'] != 1 or OPERATION not in api:
        raise ValueError('The Portal has no published Responses operation')
    api[OPERATION] = [row['name'] for row in models]
    # Codex の速度判定に使う配備属性を Portal の公開候補には含めない。
    value['responses'] = [{k: v for k, v in row.items() if k not in ('sku', 'location')} for row in models]
    return json.dumps(value, separators=(',', ':'))
