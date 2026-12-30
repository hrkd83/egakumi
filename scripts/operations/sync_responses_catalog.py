#!/usr/bin/env python3
"""Foundry の Responses 配備を読み、既存の Broker と Portal の一覧だけを同期する。"""
from __future__ import annotations

import os
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.environ['AZURE_LOGGING_ENABLE_LOG_FILE'] = 'false'

import argparse
import copy
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.arm_response import DeploymentError
from deployment.deploy_gateway import group_scope, wait_for_application
from deployment.deploy_portal import APP_API, wait_application
from deployment.helpers import responses_catalog as catalog
from deployment.helpers.credential_pools import resource_names
from deployment.helpers.registry_naming import registry_name
from deployment.lifecycle import ArmTransport
from operations.common import OperationContext, OperationError


def _backend(ctx):
    """配備時の想定と運用中の APIM 転送先が一致する場合だけ同期する。"""
    if not catalog.uses_responses(ctx.config):
        raise ValueError('No standard Responses route')
    target = ctx.service_id('apim') + '/backends/' + catalog.API_NAME + '-backend'
    backend = ctx.verify_resource(target, '2024-05-01', 'Microsoft.ApiManagement/service/backends')
    url = urlsplit(backend['properties']['url'])
    account = ctx.service_id(catalog.LANGUAGE_ACCOUNT_KEY).rsplit('/', 1)[-1]
    if url.scheme != 'https' or url.netloc.casefold() != (account + '.openai.azure.com').casefold():
        raise ValueError('The deployed Responses backend differs from the expected account')


def _read(ctx, role):
    stem = ctx.config['resourceStem']
    name = resource_names(ctx.config)['application'] if role == 'credential-broker' else 'ca-' + stem + '-portal'
    rid = group_scope(ctx.config) + '/providers/Microsoft.App/containerApps/' + name
    app = ctx.verify_resource(rid, APP_API, 'Microsoft.App/containerApps')
    props = app['properties']
    container, = props['template']['containers']
    image = registry_name(stem) + '.azurecr.io/' + role + '@sha256:'
    if (props['provisioningState'] != 'Succeeded' or props['configuration']['activeRevisionsMode'] != 'Single'
            or not props['latestRevisionName'] or props['latestRevisionName'] != props['latestReadyRevisionName']
            or container['name'] != role or not re.fullmatch(re.escape(image) + '[a-f0-9]{64}', container['image'])):
        raise ValueError('Unexpected application release')
    return app


def _container(app):
    return app['properties']['template']['containers'][0]


def _setting(app, key):
    row, = [v for v in _container(app)['env'] if v['name'] == key]
    if row.get('secretRef') or not isinstance(row.get('value'), str):
        raise ValueError('Missing application catalog')
    return row


def _expected(app, key, models, *, prefer_websockets=False):
    result = copy.deepcopy(app)
    row = _setting(result, key)
    current = json.loads(row['value'])
    if key == catalog.BROKER_ENV:
        if current.get('schemaVersion') != 1 or not isinstance(current.get('models'), list):
            raise ValueError('Upgrade the Broker before synchronizing')
        row['value'] = catalog.broker_catalog(models)
        env = _container(result)['env']
        preference = [item for item in env if item['name'] == catalog.WEBSOCKET_ENV]
        if preference:
            setting = _setting(result, catalog.WEBSOCKET_ENV)
            if not prefer_websockets:
                env.remove(setting)
            else:
                setting['value'] = 'true'
        elif prefer_websockets:
            env.append({'name': catalog.WEBSOCKET_ENV, 'value': 'true'})
    else:
        if not isinstance(current.get('responses'), list):
            raise ValueError('Upgrade the Portal before synchronizing')
        row['value'] = catalog.portal_catalog(row['value'], models)
    return result


def _verify(ctx, role, expected, *, previous_revision=None):
    if role == 'credential-broker':
        wait_for_application(ctx.config, ctx.transport,
                             previous_revision=previous_revision,
                             expected_websocket=any(item['name'] == catalog.WEBSOCKET_ENV
                                                    for item in _container(expected)['env']),
                             expected_catalog=_setting(expected, catalog.BROKER_ENV)['value'])
    else:
        wait_application(ctx.config, ctx.transport,
                         expected_image_digest=_container(expected)['image'].split('@')[1],
                         expected_model_availability=_setting(expected, catalog.PORTAL_ENV)['value'])
    if _container(_read(ctx, role)) != _container(expected):
        raise ValueError('Unexpected application configuration after catalog synchronization')


def synchronize(ctx, *, execute=False, allow_empty=False):
    _backend(ctx)
    models = catalog.read_models(ctx.config, ctx.state, ctx.transport, allow_empty=allow_empty)
    prefer_websockets = catalog.prefer_websockets(ctx.config, ctx.transport, config_path=ctx.config_path)
    applications = {}
    for role, key in [('credential-broker', catalog.BROKER_ENV), ('portal', catalog.PORTAL_ENV)]:
        before = _read(ctx, role)
        expected = _expected(before, key, models, prefer_websockets=prefer_websockets)
        applications[role] = before, expected
    changes = [role for role, (before, expected) in applications.items()
               if _container(before) != _container(expected)]
    report = {'models': len(models), 'applications': changes, 'updated': [],
              'preferWebsockets': prefer_websockets}
    if not execute:
        ctx.record('responses-catalog', {'status': 'planned', **report})
        return report
    # 両方の事前照合を終えてから順に更新する。途中停止時は再実行で残りだけを更新する。
    ctx.record('responses-catalog', {'status': 'started', **report})
    for role, (before, expected) in applications.items():
        if role not in changes:
            # 前回の PATCH 直後に止まった場合も、稼働中のリビジョンを照合する。
            _verify(ctx, role, expected)
            continue
        current = _read(ctx, role)
        if (current['properties']['latestRevisionName'] != before['properties']['latestRevisionName']
                or current['properties']['template'] != before['properties']['template']):
            raise ValueError('The application changed before synchronization')
        headers = {'If-Match': current['etag']} if current.get('etag') else None
        body = {'properties': {'template': {'containers': [_container(expected)]}}}
        result = ctx.request('PATCH', current['id'], APP_API, body, headers=headers)
        if result['statusCode'] not in (200, 201, 202):
            raise OperationError('Catalog synchronization was not accepted')
        _verify(ctx, role, expected, previous_revision=current['properties']['latestRevisionName'])
        report['updated'].append(role)
        ctx.record('responses-catalog', {'status': 'verified', **report})
    ctx.record('responses-catalog', {'status': 'completed', **report})
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--execute', action='store_true', help='差分のあるアプリの設定を更新する')
    parser.add_argument('--allow-empty', action='store_true', help='配備の全廃時に限り空の一覧を許可する')
    args = parser.parse_args(argv)
    try:
        ctx = OperationContext.for_deployment(args.config)
        with ctx.locked():
            ctx.transport = ArmTransport(ctx.config)
            report = synchronize(ctx, execute=args.execute, allow_empty=args.allow_empty)
        print(json.dumps(report))
        return 0
    except (OperationError, DeploymentError, KeyError, TypeError, ValueError, AttributeError, OSError):
        print('Responses catalog sync stopped. Confirm the Foundry inventory, application revisions and operation records.',
              file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
