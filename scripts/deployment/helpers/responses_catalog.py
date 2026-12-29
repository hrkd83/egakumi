"""Responses の接続先から、Portal と Broker に渡す実配備の一覧を作る。"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from .foundry_accounts import LANGUAGE_ACCOUNT_KEY, ai_account_ids


ARM_VERSION = '2025-06-01'
BROKER_ENV = 'FOUNDRY_RESPONSES_CATALOG'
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
